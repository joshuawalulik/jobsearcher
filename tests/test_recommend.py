"""Recommendation rules: pure, so every screen is tested without a database."""

from datetime import date

import pytest

import recommend

TODAY = date(2026, 3, 9)
ALIASES = {"company_suffixes": ["Inc"], "company_aliases": [["Globex", "Globex Corp"]],
           "snoozed_companies": ["Initech"]}
YEARS = {"junior_max": 1, "senior_min": 5}
CFG = {
    "min_score": 40, "max_per_run": 2, "levels": ["mid"],
    "title_hold_words": ["senior", "staff", "lead"],
    "level_phrases": ["senior and staff-level"],
    "visa_ad_min_hits": 2,
    "visa_ad_phrases": ["job offered or related occupation", "foreign equivalent", "indicate job code"],
    "max_office_days": 4, "pay_floor": 125000, "hold_skip_verdicts": True,
    "company_note": {"open_lanes": ["applied", "interviewing"], "rejected_days": 60},
    "caveat_phrases": {"on_call": ["on-call"], "travel": ["travel required"]},
}
BODY = "Build product features in React and TypeScript. 3+ years of experience. Pay $150,000 - $180,000."


def job(**over):
    base = {"id": 1, "title": "Software Engineer", "company": "Acme", "description": BODY,
            "score": 60.0, "fit_verdict": None}
    return {**base, **over}


def app(**over):
    base = {"id": 7, "job_id": 99, "company": "Acme", "title": "Backend Engineer",
            "lane": "applied", "since": "2026-03-01"}
    return {**base, **over}


def judge(j, apps=(), cfg=CFG):
    return recommend.judge(j, list(apps), cfg, aliases=ALIASES, years_cfg=YEARS, today=TODAY)


# --- readers ---------------------------------------------------------------


@pytest.mark.parametrize("text, top", [
    ("Base pay is $115K-$135K plus equity.", 135000),
    ("$115,000 to $135,000 a year", 135000),
    ("The range is $98,000 - $120,000 USD.", 120000),
    ("$115-135K depending on level", 135000),
    ("NYC: $150,000 - $180,000. Remote: $120,000 - $140,000.", 180000),
    ("We raised $50M and offer a $5,000 stipend.", None),
    ("A $10,000 sign-on bonus.", None),
    ("$45 - $60 per hour", None),
    ("", None),
    (None, None),
])
def test_pay_ceiling_reads_ranges_only(text, top):
    assert recommend.pay_ceiling(text) == top


@pytest.mark.parametrize("text, days", [
    ("Willingness to work in person at our office 5 days a week", 5),
    ("This is an in-office position (5 days/week) in New York", 5),
    ("We are in the office four days per week, Monday to Thursday.", 4),
    ("Hybrid: 2-3 days in office.", 3),
    ("Work site: 3 days / week in-office", 3),
    # Two offices, two figures: the lower one stands.
    ("NYC staff work from the office three days per week.\n"
     "Singapore staff work on-site five days per week.", 3),
    ("Ships within 5 days. Our office has snacks.", None),
    ("30 days of paid leave. Remote friendly.", None),
    (None, None),
])
def test_office_days(text, days):
    assert recommend.office_days(text) == days


def test_normalize_title_ignores_case_spacing_and_punctuation():
    assert recommend.normalize_title("Software  Engineer, Full-Stack ") == \
        recommend.normalize_title("software engineer full stack")
    assert recommend.normalize_title("Engineer, C++") != recommend.normalize_title("Engineer, C#")


# --- screens ---------------------------------------------------------------


def test_a_clean_job_is_recommended_with_its_score_in_the_reason():
    verdict = judge(job())
    assert verdict.decision == recommend.RECOMMEND
    assert "scored 60" in verdict.reason and "bar 40" in verdict.reason
    assert verdict.caveats == []


def test_same_role_at_the_same_company_is_held_whatever_the_lane():
    for lane in ("applied", "rejected", "skipped", "considering"):
        verdict = judge(job(), [app(title="software engineer", lane=lane)])
        assert verdict.decision == recommend.HOLD
        assert "same role as application 7" in verdict.reason and lane in verdict.reason


def test_same_role_matches_through_company_aliases_and_not_across_companies():
    held = judge(job(company="Globex Corp"), [app(company="Globex", title="Software Engineer")])
    assert held.decision == recommend.HOLD
    other = judge(job(company="Acme"), [app(company="Globex", title="Software Engineer")])
    assert other.decision == recommend.RECOMMEND


def test_a_job_is_not_a_repost_of_its_own_application():
    assert judge(job(id=99), [app(title="Software Engineer")]).decision == recommend.RECOMMEND


def test_snoozed_company_is_held():
    verdict = judge(job(company="Initech"))
    assert (verdict.decision, verdict.reason) == (recommend.HOLD, "company snoozed: Initech")


def test_another_application_at_the_company_is_a_caveat_never_a_hold():
    verdict = judge(job(), [app()])
    assert verdict.decision == recommend.RECOMMEND
    assert verdict.caveats == ["application 7 there is open (applied): Backend Engineer"]


def test_a_recent_rejection_is_mentioned_and_an_old_one_is_not():
    recent = judge(job(), [app(lane="rejected", since="2026-02-20")])
    assert recent.caveats == ["application 7 there was turned down 17 days ago: Backend Engineer"]
    old = judge(job(), [app(lane="rejected", since="2025-11-01")])
    assert old.caveats == []


def test_visa_ad_needs_the_wording_in_a_set():
    one = judge(job(description=BODY + " Bachelor's degree or foreign equivalent."))
    assert one.decision == recommend.RECOMMEND
    two = judge(job(description=BODY + " Job offered or related occupation. Indicate job code 12."))
    assert two.decision == recommend.HOLD
    assert "labor-certification ad" in two.reason and "'indicate job code'" in two.reason


def test_level_words_in_the_title_hold_even_when_the_years_read_mid():
    verdict = judge(job(title="Senior Software Engineer"))
    assert (verdict.decision, verdict.reason) == (recommend.HOLD, "title says 'senior'")


def test_the_scorers_level_reading_holds_a_senior_years_line():
    verdict = judge(job(description="8+ years of experience building services. $150,000 - $180,000."))
    assert verdict.decision == recommend.HOLD
    assert verdict.reason.startswith("senior level: description asks for 8+ years")


def test_body_wording_that_contradicts_the_title_holds():
    verdict = judge(job(description=BODY + " We hire senior and staff-level engineers."))
    assert verdict.reason == "the description says 'senior and staff-level'"


def test_office_days_over_the_limit_hold_and_at_the_limit_are_a_caveat():
    five = judge(job(description=BODY + "\nIn the office 5 days a week."))
    assert five.reason == "5 days a week in the office (limit 4)"
    four = judge(job(description=BODY + "\nIn the office 4 days a week."))
    assert four.decision == recommend.RECOMMEND
    assert "4 days a week in the office" in four.caveats


def test_pay_under_the_floor_holds_and_missing_pay_is_a_caveat():
    low = judge(job(description="3+ years of experience. Pay is $98,000 - $120,000."))
    assert low.reason == "pay tops out at $120,000, under the $125,000 floor"
    none = judge(job(description="3+ years of experience building product."))
    assert none.decision == recommend.RECOMMEND
    assert none.caveats == ["no pay range in the posting"]


def test_a_skip_opinion_holds_only_when_the_profile_says_so():
    assert judge(job(fit_verdict="skip")).reason == "second opinion on file says skip"
    relaxed = judge(job(fit_verdict="skip"), cfg={**CFG, "hold_skip_verdicts": False})
    assert relaxed.decision == recommend.RECOMMEND
    assert "second opinion on file says skip" in relaxed.caveats


def test_an_apply_or_caveats_opinion_never_changes_the_decision_or_the_reason():
    plain = judge(job())
    for verdict in ("apply", "caveats"):
        assert judge(job(fit_verdict=verdict)) == plain


def test_caveat_phrases_are_labelled_and_quoted():
    verdict = judge(job(description=BODY + " Joins the on-call rotation. Travel required."))
    assert verdict.caveats == ["on call: 'on-call'", "travel: 'travel required'"]


def test_every_screen_is_off_with_an_empty_config():
    wild = job(title="Senior Staff Engineer", company="Initech", fit_verdict="skip",
               description="In the office 5 days a week. $50,000 - $60,000. 3+ years of experience.")
    verdict = recommend.judge(wild, [], {}, aliases={}, years_cfg=YEARS, today=TODAY)
    assert verdict.decision == recommend.RECOMMEND


# --- pick ------------------------------------------------------------------


def pick(candidates, apps=(), cfg=CFG):
    return recommend.pick(candidates, list(apps), cfg, aliases=ALIASES, years_cfg=YEARS, today=TODAY)


def test_pick_ranks_by_score_then_id_and_caps_the_list():
    jobs = [job(id=1, score=50.0, title="A Engineer"), job(id=2, score=70.0, title="B Engineer"),
            job(id=3, score=50.0, title="C Engineer"), job(id=4, score=45.0, title="D Engineer"),
            job(id=5, score=39.9, title="E Engineer")]
    out = pick(jobs)
    assert [(e["job"]["id"], e["decision"], e["rank"]) for e in out] == [
        (2, recommend.RECOMMEND, 1), (1, recommend.RECOMMEND, 2),
        (3, recommend.OVER_CAP, None), (4, recommend.OVER_CAP, None),
    ]
    assert out[2]["reason"] == "passed every screen; the run's list is capped at 2"


def test_pick_leaves_out_what_is_under_the_bar_or_unscored():
    assert pick([job(score=39.0), job(id=2, score=None)]) == []


def test_a_held_job_does_not_use_a_slot():
    jobs = [job(id=1, score=80.0, title="Senior Engineer"), job(id=2, score=60.0),
            job(id=3, score=50.0, title="Frontend Engineer")]
    out = pick(jobs)
    assert [(e["job"]["id"], e["decision"]) for e in out] == [
        (2, recommend.RECOMMEND), (3, recommend.RECOMMEND), (1, recommend.HOLD)]


def test_two_postings_of_one_role_count_once():
    jobs = [job(id=1, score=60.0), job(id=2, score=55.0, title="software engineer")]
    out = pick(jobs)
    assert out[0]["decision"] == recommend.RECOMMEND
    assert (out[1]["decision"], out[1]["reason"]) == (
        recommend.HOLD, "second posting of a role already listed (job 1)")


def test_no_cap_lists_everything_that_passes():
    jobs = [job(id=i, score=60.0 - i, title=f"Engineer {i}") for i in range(1, 6)]
    out = pick(jobs, cfg={**CFG, "max_per_run": 0})
    assert [e["rank"] for e in out] == [1, 2, 3, 4, 5]


def test_pick_is_a_pure_function_of_its_inputs():
    jobs = [job(id=i, score=40.0 + i, title=f"Engineer {i}") for i in range(1, 5)]
    assert pick(jobs) == pick(list(reversed(jobs)))
