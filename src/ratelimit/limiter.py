"""Redis-backed atomic rate-limit decisions."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import redis.asyncio as redis

from .errors import ApiError
from .policies import EffectivePolicy

ROUTE_IDS = {"demo.resource", "demo.weighted", "usage.read"}


class LimiterUnavailableError(Exception):
    """Redis could not make an atomic decision."""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    algorithm: str
    limit: int | None
    window_seconds: int | None
    capacity: int | None
    refill_rate_per_second: Decimal | None
    remaining: int | None
    available_tokens: int | None
    reset_after_seconds: int | None
    retry_after_seconds: int | None

    def denial_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {
            "algorithm": self.algorithm,
            "retry_after_seconds": self.retry_after_seconds,
        }
        return details

    def usage_state(self) -> dict[str, Any]:
        if self.algorithm == "token_bucket":
            return {
                "capacity": self.capacity,
                "available_tokens": self.available_tokens,
                "refill_rate_per_second": _decimal_number(self.refill_rate_per_second),
            }
        used = None
        if self.limit is not None and self.remaining is not None:
            used = max(0, self.limit - self.remaining)
        return {
            "window_seconds": self.window_seconds,
            "limit": self.limit,
            "used": used,
            "remaining": self.remaining,
            "reset_after_seconds": self.reset_after_seconds,
        }


def _decimal_number(value: Decimal | None) -> int | float | None:
    if value is None:
        return None
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return int(normalized)
    return float(normalized)


def build_rate_limit_key(
    *,
    tenant_id: uuid.UUID,
    api_key_id: uuid.UUID | None,
    route_id: str,
    policy: EffectivePolicy,
) -> str:
    if route_id not in ROUTE_IDS:
        raise ValueError("unsupported route_id")
    if policy.scope == "api_key":
        if api_key_id is None:
            raise ValueError("api_key_id required for key scope")
        scope_part = f"scope:k:{api_key_id}"
    elif policy.scope == "tenant":
        scope_part = "scope:t"
    else:
        raise ValueError("unsupported scope")

    suffix = {
        "fixed_window": "fw",
        "sliding_window_log": "swl",
        "token_bucket": "tb",
    }[policy.algorithm]
    return (
        f"rl:{{t:{tenant_id}}}:{scope_part}:route:{route_id}:"
        f"policy:{policy.policy_id}:v:{policy.version}:{suffix}"
    )


_FIXED_WINDOW_LUA = r"""
local t = redis.call('TIME')
local now = tonumber(t[1])
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local window_id = math.floor(now / window)
local key = KEYS[1] .. ':' .. tostring(window_id)
local current = tonumber(redis.call('GET', key) or '0')
local elapsed = now % window
local reset_after = window - elapsed
if reset_after <= 0 then reset_after = window end
if current >= limit then
  local remaining = limit - current
  if remaining < 0 then remaining = 0 end
  return {0, remaining, reset_after, limit, current}
end
current = redis.call('INCR', key)
if current == 1 then
  redis.call('EXPIRE', key, reset_after)
end
local remaining = limit - current
if remaining < 0 then remaining = 0 end
return {1, remaining, reset_after, limit, current}
"""


_SLIDING_WINDOW_LUA = r"""
local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local limit = tonumber(ARGV[1])
local window_seconds = tonumber(ARGV[2])
local window_ms = window_seconds * 1000
local member = ARGV[3]
local cutoff = now_ms - window_ms
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
local count = tonumber(redis.call('ZCARD', KEYS[1]))
if count >= limit then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local retry_after = window_seconds
  if oldest[2] ~= nil then
    local oldest_score = tonumber(oldest[2])
    local retry_ms = (oldest_score + window_ms) - now_ms
    retry_after = math.ceil(retry_ms / 1000)
    if retry_after < 1 then retry_after = 1 end
  end
  return {0, 0, retry_after, limit, count, retry_after}
end
redis.call('ZADD', KEYS[1], now_ms, member)
redis.call('EXPIRE', KEYS[1], window_seconds + 1)
local used = count + 1
local remaining = limit - used
if remaining < 0 then remaining = 0 end
local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
local reset_after = window_seconds
if oldest[2] ~= nil then
  local oldest_score = tonumber(oldest[2])
  local reset_ms = (oldest_score + window_ms) - now_ms
  reset_after = math.ceil(reset_ms / 1000)
  if reset_after < 0 then reset_after = 0 end
end
return {1, remaining, reset_after, limit, used, 0}
"""


_TOKEN_BUCKET_LUA = r"""
local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local state = redis.call('HMGET', KEYS[1], 'tokens', 'last_refill_ms')
local tokens = tonumber(state[1])
local last_refill_ms = tonumber(state[2])
if tokens == nil or last_refill_ms == nil then
  tokens = capacity
  last_refill_ms = now_ms
end
local elapsed_ms = now_ms - last_refill_ms
if elapsed_ms < 0 then elapsed_ms = 0 end
tokens = math.min(capacity, tokens + ((elapsed_ms / 1000) * refill_rate))
if cost > tokens then
  local deficit = cost - tokens
  local retry_after = 0
  if refill_rate > 0 then
    retry_after = math.ceil(deficit / refill_rate)
    if retry_after < 1 then retry_after = 1 end
  end
  redis.call('HMSET', KEYS[1], 'tokens', tokens, 'last_refill_ms', now_ms)
  redis.call('EXPIRE', KEYS[1], ttl)
  local available = math.floor(tokens)
  if available < 0 then available = 0 end
  return {0, available, retry_after, capacity, cost}
end
tokens = tokens - cost
redis.call('HMSET', KEYS[1], 'tokens', tokens, 'last_refill_ms', now_ms)
redis.call('EXPIRE', KEYS[1], ttl)
local available = math.floor(tokens)
if available < 0 then available = 0 end
return {1, available, 0, capacity, cost}
"""


def _ttl_for_token_bucket(policy: EffectivePolicy) -> int:
    # Enough time for an empty bucket to refill fully, plus buffer.
    assert policy.capacity is not None and policy.refill_rate_per_second is not None
    refill_rate = float(policy.refill_rate_per_second)
    seconds = math.ceil(policy.capacity / refill_rate) if refill_rate > 0 else 1
    return max(2, seconds + 60)


async def check_rate_limit(
    client: redis.Redis,
    *,
    policy: EffectivePolicy,
    tenant_id: uuid.UUID,
    api_key_id: uuid.UUID | None,
    route_id: str,
    cost: int = 1,
) -> RateLimitDecision:
    key = build_rate_limit_key(
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        route_id=route_id,
        policy=policy,
    )

    try:
        if policy.algorithm == "fixed_window":
            result = await client.eval(_FIXED_WINDOW_LUA, 1, key, policy.limit_value, policy.window_seconds)
            allowed, remaining, reset_after, limit, _used = [int(v) for v in result]
            return RateLimitDecision(
                allowed=allowed == 1,
                algorithm=policy.algorithm,
                limit=limit,
                window_seconds=int(policy.window_seconds or 0),
                capacity=None,
                refill_rate_per_second=None,
                remaining=remaining,
                available_tokens=None,
                reset_after_seconds=reset_after,
                retry_after_seconds=None if allowed == 1 else reset_after,
            )

        if policy.algorithm == "sliding_window_log":
            member = f"{uuid.uuid4().hex}:{cost}"
            result = await client.eval(
                _SLIDING_WINDOW_LUA,
                1,
                key,
                policy.limit_value,
                policy.window_seconds,
                member,
            )
            allowed, remaining, reset_after, limit, _used, retry_after = [int(v) for v in result]
            return RateLimitDecision(
                allowed=allowed == 1,
                algorithm=policy.algorithm,
                limit=limit,
                window_seconds=int(policy.window_seconds or 0),
                capacity=None,
                refill_rate_per_second=None,
                remaining=remaining,
                available_tokens=None,
                reset_after_seconds=reset_after,
                retry_after_seconds=None if allowed == 1 else retry_after,
            )

        if policy.algorithm == "token_bucket":
            if policy.capacity is None or policy.refill_rate_per_second is None:
                raise ApiError(503, "SERVICE_UNAVAILABLE", "Policy configuration unavailable")
            ttl = _ttl_for_token_bucket(policy)
            result = await client.eval(
                _TOKEN_BUCKET_LUA,
                1,
                key,
                policy.capacity,
                str(policy.refill_rate_per_second),
                cost,
                ttl,
            )
            allowed, available, retry_after, capacity, _cost = [int(float(v)) for v in result]
            return RateLimitDecision(
                allowed=allowed == 1,
                algorithm=policy.algorithm,
                limit=None,
                window_seconds=None,
                capacity=capacity,
                refill_rate_per_second=policy.refill_rate_per_second,
                remaining=None,
                available_tokens=available,
                reset_after_seconds=retry_after if allowed != 1 else 0,
                retry_after_seconds=None if allowed == 1 else retry_after,
            )

        raise ApiError(503, "SERVICE_UNAVAILABLE", "Policy configuration unavailable")
    except ApiError:
        raise
    except Exception as exc:
        raise LimiterUnavailableError("redis unavailable") from exc
