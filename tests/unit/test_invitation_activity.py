from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.modules.core.routes import (
    _is_invitation_activity_active,
    _invitation_link_signature,
    _invitation_reward_for_count,
    _split_invitation_keywords,
)


def test_invitation_keywords_support_english_chinese_commas_and_whitespace():
    assert _split_invitation_keywords(" 邀请,拉人， 分享\n") == ["邀请", "拉人", "分享"]


def test_invitation_keywords_ignore_empty_parts():
    assert _split_invitation_keywords("邀请，，,  ,拉人") == ["邀请", "拉人"]


def test_invitation_activity_time_window():
    now = datetime(2026, 11, 23, 21, 0)
    activity = SimpleNamespace(
        enabled=True,
        activity_start=now - timedelta(minutes=1),
        activity_end=now + timedelta(minutes=1),
    )
    assert _is_invitation_activity_active(activity, now) is True
    assert _is_invitation_activity_active(activity, now - timedelta(minutes=2)) is False
    assert _is_invitation_activity_active(activity, now + timedelta(minutes=2)) is False


def test_invitation_activity_without_time_limits_is_active():
    activity = SimpleNamespace(enabled=True, activity_start=None, activity_end=None)
    assert _is_invitation_activity_active(activity, datetime(2026, 11, 23, 21, 0)) is True


def test_invitation_activity_normalizes_aware_now():
    activity = SimpleNamespace(
        enabled=True,
        activity_start=datetime(2026, 11, 23, 21, 0),
        activity_end=datetime(2026, 11, 23, 22, 0),
    )
    aware_now = datetime(2026, 11, 23, 13, 30, tzinfo=timezone.utc)
    assert _is_invitation_activity_active(activity, aware_now) is True


def test_disabled_invitation_activity_is_inactive():
    activity = SimpleNamespace(enabled=False, activity_start=None, activity_end=None)
    assert _is_invitation_activity_active(activity, datetime(2026, 11, 23, 21, 0)) is False


def test_invitation_reward_waits_until_minimum_invites():
    activity = SimpleNamespace(reward_points=10, minimum_invites=3)
    assert _invitation_reward_for_count(activity, 1) == 0
    assert _invitation_reward_for_count(activity, 2) == 0
    assert _invitation_reward_for_count(activity, 3) == 10
    assert _invitation_reward_for_count(activity, 4) == 10


def test_invitation_reward_treats_invalid_minimum_as_one():
    activity = SimpleNamespace(reward_points=10, minimum_invites=0)
    assert _invitation_reward_for_count(activity, 1) == 10


def test_invitation_reward_handles_empty_legacy_reward():
    activity = SimpleNamespace(reward_points=None, minimum_invites=1)
    assert _invitation_reward_for_count(activity, 1) == 0


def test_invitation_link_signature_is_deterministic_and_input_bound():
    signature = _invitation_link_signature(1001, 22, "bot-token")
    assert signature == _invitation_link_signature(1001, 22, "bot-token")
    assert len(signature) == 12
    assert signature != _invitation_link_signature(1002, 22, "bot-token")
    assert signature != _invitation_link_signature(1001, 23, "bot-token")
    assert signature != _invitation_link_signature(1001, 22, "other-token")
