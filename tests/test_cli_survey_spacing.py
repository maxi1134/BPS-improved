"""A command-line robot survey checks how often BPS updates the tag.

Beta only: this is where #152's update_interval option (1 to 10 s) meets the
stack's command-line survey (tools/bps_eval.py survey drive). A survey run
from the panel makes BPS track every second while it records; the CLI records
over REST and can't, so at 10 s a 60 s stop could hear too few positions after
its settle and fail as "tag not heard". The CLI measures the spacing of the
tag's positions before driving and refuses a dwell too short for it.
"""
import pytest

import test_eval
from test_eval import ev


class _Feed:
    """/api/bps/cords on a fake clock: the tag's 'updated' moves on at the
    given publish times, the clock moves on with each pause."""

    def __init__(self, publishes, tracker="tag"):
        self.publishes = list(publishes)
        self.tracker = tracker
        self.now = 0.0
        self.calls = 0

    def clock(self):
        return self.now

    def pause(self, s):
        self.now += s

    def get(self, url, token):
        assert url.endswith("/api/bps/cords")
        self.calls += 1
        done = [t for t in self.publishes if t <= self.now]
        rows = [{"ent": "phone", "updated": 5.0}]
        if done:
            rows.append({"ent": self.tracker, "updated": 1_800_000_000.0 + done[-1]})
        return rows


def _spacing(monkeypatch, feed, **kw):
    monkeypatch.setattr(ev, "_get", feed.get)
    return ev._publish_spacing("http://ha", "t", "tag", clock=feed.clock, pause=feed.pause, **kw)


def test_the_spacing_of_a_ten_second_interval(monkeypatch):
    feed = _Feed([0.0, 10.0, 20.0, 30.0])
    assert _spacing(monkeypatch, feed) == pytest.approx(10.0)
    assert feed.now == pytest.approx(20.0)


def test_one_second_is_quick_to_tell(monkeypatch):
    feed = _Feed([0.0, 1.0, 2.0, 3.0, 4.0])
    assert _spacing(monkeypatch, feed) == pytest.approx(1.0)
    assert feed.now <= 2.0


def test_a_pass_that_missed_the_tag_does_not_count_against_it(monkeypatch):
    # 0, then a skipped pass at 10, then 20 and 30: the gaps are 20 and 10.
    feed = _Feed([0.0, 20.0, 30.0])
    assert _spacing(monkeypatch, feed) == pytest.approx(10.0)


@pytest.mark.parametrize("rows", [
    [],                                         # nothing published
    [{"ent": "phone", "updated": 5.0}],         # not the tag
    [{"ent": "tag"}],                           # an older BPS: no stamp
    [{"ent": "tag", "updated": "soon"}],
    [{"ent": "tag", "updated": True}],
    None,
])
def test_no_stamp_means_no_answer_at_once(monkeypatch, rows):
    calls = []

    def get(url, token):
        calls.append(url)
        return rows
    monkeypatch.setattr(ev, "_get", get)
    assert ev._publish_spacing("http://ha", "t", "tag", pause=lambda s: pytest.fail("waited")) is None
    assert len(calls) == 1


def test_bps_out_of_reach_means_no_answer(monkeypatch):
    def get(url, token):
        raise OSError("refused")
    monkeypatch.setattr(ev, "_get", get)
    assert ev._publish_spacing("http://ha", "t", "tag", pause=lambda s: None) is None


def test_a_tag_that_stops_updating_runs_out_of_time(monkeypatch):
    feed = _Feed([0.0])
    assert _spacing(monkeypatch, feed, budget_s=12.0) is None
    assert 12.0 <= feed.now <= 12.5


def test_two_positions_before_the_time_runs_out_are_an_answer(monkeypatch):
    # The third would come at 40 s, past the 35 s budget: the one gap counts.
    feed = _Feed([0.0, 20.5, 41.0])
    assert _spacing(monkeypatch, feed) == pytest.approx(20.5)
    assert 35.0 <= feed.now <= 35.5


@pytest.mark.parametrize("spacing, dwell, refused", [
    (None, 45.0, False),     # couldn't tell: refuses nothing
    (1.0, 45.0, False),
    (1.5, 45.0, False),
    (5.1, 60.0, False),      # 30 + 4 * 5.1 = 50.4
    (10.0, 60.0, True),      # 30 + 4 * 10 = 70
    (10.0, 70.0, False),
    (10.0, 90.0, False),     # the CLI's default dwell
    (10.3, 70.0, True),
])
def test_the_dwell_must_cover_the_settle_and_enough_positions(spacing, dwell, refused):
    problem = ev._dwell_problem("tag", spacing, dwell, 30.0)
    assert (problem is not None) == refused
    if refused:
        assert "update_interval to 1" in problem and "--dwell" in problem


@pytest.mark.parametrize("spacing, suggested", [
    (10.0, 75),      # 30 + 4 * (10 + 1) = 74, up to 75: a jittery next measurement can't refuse it
    (10.24, 75),     # 30 + 4 * 11.24 = 74.96
    (8.0, 70),       # 30 + 4 * 9 = 66
    (17.0, 105),     # 30 + 4 * 18 = 102
])
def test_the_refusal_names_a_dwell_that_works(spacing, suggested):
    problem = ev._dwell_problem("tag", spacing, 60.0, 30.0)
    assert f"--dwell {suggested} or more" in problem
    assert f"only every {spacing:.0f} s" in problem
    assert "passes that didn't hear the tag" in problem
    assert ev._dwell_problem("tag", spacing, float(suggested), 30.0) is None
    assert ev._dwell_problem("tag", spacing * 1.025, float(suggested), 30.0) is None


def test_gaps_no_interval_can_make_are_not_blamed_on_it():
    # update_interval is 10 s at most: 17 s between positions means passes
    # that didn't hear the tag, and update_interval 1 wouldn't help.
    assert "update_interval to 1" in ev._dwell_problem("tag", 11.0, 60.0, 30.0)
    assert "update_interval to 1" not in ev._dwell_problem("tag", 17.0, 60.0, 30.0)


def _drive(tmp_path, monkeypatch, capsys, spacing, dwell=60.0):
    seen = []

    def measured(base, token, tracker, **kw):
        seen.append(tracker)
        return spacing
    monkeypatch.setattr(ev, "_publish_spacing", measured)
    states = [{"entity_id": "sensor.tag_distance_to_rx_a", "attributes": {}},
              {"entity_id": "sensor.tag_distance_to_rx_b", "attributes": {}}]
    rc, out = test_eval._cli_drive(tmp_path, monkeypatch, capsys, states, extra={"dwell": dwell})
    return rc, out.out, seen


def test_the_cli_refuses_a_dwell_too_short_for_the_interval(tmp_path, monkeypatch, capsys):
    rc, out, seen = _drive(tmp_path, monkeypatch, capsys, 10.0)
    assert rc == 1 and seen == ["tag"]
    assert "Not driving:" in out and "--dwell 75 or more" in out, out
    assert "Type yes" not in out


def test_the_cli_drives_on_at_one_second(tmp_path, monkeypatch, capsys):
    rc, out, seen = _drive(tmp_path, monkeypatch, capsys, 1.0)
    assert seen == ["tag"]
    assert "Not driving:" not in out and "update_interval" not in out, out
    assert "About to drive" in out


def test_the_cli_drives_on_with_a_long_enough_dwell(tmp_path, monkeypatch, capsys):
    rc, out, _seen = _drive(tmp_path, monkeypatch, capsys, 10.0, dwell=90.0)
    assert "Not driving:" not in out and "About to drive" in out, out


def test_the_cli_says_when_it_could_not_tell(tmp_path, monkeypatch, capsys):
    rc, out, _seen = _drive(tmp_path, monkeypatch, capsys, None)
    assert "note: couldn't tell how often BPS updates 'tag'" in out, out
    assert "Not driving:" not in out and "About to drive" in out, out
