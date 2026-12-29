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
    "application_caps": {"read_postings": True,
                         "companies": [{"company": "Globex", "max": 2, "days": 365}]},
    "stack_gaps": {
        "max_shown": 2, "terms": ["python", "go", "kotlin", "terraform"],
        "have": ["java", "typescript"], "cues": ["must", "require", "expert", "proficien", "strong"],
        "soft": ["nice to have", "not required", "or similar"], "ignore": ["go-to", "go deep"],
    },
    "senior_signals": {"pay_start": 190000, "duty_min_hits": 2,
                       "duty_phrases": ["technical direction", "mentor", "lead a team"], "years": 5},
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
    assert five.reason == "asks for 5 days a week in the office; you allow up to 4"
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


# --- second copies: link or requisition number ------------------------------


@pytest.mark.parametrize("fields, tokens", [
    ({"url": "https://jobs.acme.example/job/Software-Engineer_R0139261-1"}, {"0139261"}),
    ({"url": "https://acme.example/careers/job/?gh_jid=8367902"}, {"8367902"}),
    ({"url": "https://jobs.acme.example/3f2a9c1e-123456ab-77"}, set()),       # digits inside a slug
    ({"url": "https://acme.example/jobs/10001"}, set()),                      # five digits: a zip code
    ({"url": "https://acme.example/j/1", "description": "Req: R0139261\nWork site: remote"}, {"0139261"}),
    ({"url": None, "description": "We filled 1234567 orders."}, set()),       # only the Req line is read
    ({}, set()),
])
def test_req_tokens(fields, tokens):
    assert recommend.req_tokens(fields) == tokens


def test_a_feed_copy_with_the_same_req_number_is_held_whatever_the_names_say():
    tracked = app(company="Initrode", title="Software Engineer (Payments, Backend)",
                  url="https://initrode.example/job/Software-Engineer_R0139261-1")
    copy = job(company="Globex", title="Software Engineer", url="https://globex.example/careers/job/274923",
               description="Req: R0139261\n" + BODY)
    verdict = judge(copy, [tracked])
    assert verdict.decision == "hold"
    assert verdict.reason == "same posting as application 7 (applied): requisition 0139261 matches"


def test_the_same_link_is_held_and_a_shared_careers_page_is_not():
    link = "https://acme.example/careers/job/?gh_jid=8367902"
    same = judge(job(url=link + "/"), [app(company="Umbrella", title="Other", url=link.upper())])
    assert same.reason == "same posting as application 7 (applied): the link matches"
    sibling = judge(job(url="https://acme.example/careers/job/?gh_jid=8089859"),
                    [app(company="Umbrella", title="Other", url=link)])
    assert sibling.decision == "recommend"
    assert judge(job(url=None), [app(company="Umbrella", title="Other", url=None)]).decision == "recommend"


def test_a_job_is_never_a_copy_of_its_own_application():
    link = "https://acme.example/jobs/8367902"
    assert judge(job(id=99, url=link), [app(job_id=99, company="Umbrella", url=link)]).decision == "recommend"


# --- application caps --------------------------------------------------------


@pytest.mark.parametrize("text, cap", [
    ("Application Limit: Candidates may submit no more than 3 applications in any 90 days.", (3, 90)),
    ("Candidates may submit a maximum of 3 applications within a 6-month period", (3, 180)),
    ("Candidates may submit up to 9 active applications within a 60-day period", (9, 60)),
    ("please consider applying for a maximum of 3 roles within 12 months", (3, 360)),
    ("We process up to 3 applications a minute.", None),
    ("Work up to 3 days in the office per week", None),
    ("", None),
    (None, None),
])
def test_stated_cap(text, cap):
    assert recommend.stated_cap(text) == cap


CAPPED = BODY + " Candidates may submit no more than 2 applications in any 90 days."


def test_below_the_cap_is_a_caveat_with_the_count():
    one = app(applied_at="2026-02-20")
    verdict = judge(job(description=CAPPED), [one])
    assert verdict.decision == "recommend"
    assert "application cap from the posting: 2 per 90 days, 1 used" in verdict.caveats


def test_at_the_cap_holds_and_says_when_a_slot_opens():
    used = [app(id=7, applied_at="2026-01-10"), app(id=8, applied_at="2026-02-20")]
    verdict = judge(job(description=CAPPED), used)
    assert verdict.decision == "hold"
    assert verdict.reason == (
        "application cap from the posting: 2 per 90 days, 2 used; the next slot opens 2026-04-10"
    )


def test_the_cap_counts_only_submitted_applications_at_that_company_inside_the_window():
    apps = [
        app(id=7, applied_at="2026-02-20"),
        app(id=8, applied_at=None, lane="considering"),      # never submitted
        app(id=9, applied_at="2025-11-01"),                  # outside the 90 days
        app(id=10, applied_at="2026-03-01", company="Umbrella"),
    ]
    verdict = judge(job(description=CAPPED), apps)
    assert "application cap from the posting: 2 per 90 days, 1 used" in verdict.caveats


def test_a_cap_from_the_profile_applies_through_company_aliases_and_the_posting_wins():
    used = [app(id=7, company="Globex", applied_at="2026-01-10"),
            app(id=8, company="Globex", applied_at="2025-06-01")]
    held = judge(job(company="Globex Corp"), used)
    assert held.reason.startswith("application cap from your profile: 2 per 365 days, 2 used")
    stated = judge(job(company="Globex Corp", description=BODY + " A maximum of 5 applications within 30 days."), used)
    assert "application cap from the posting: 5 per 30 days, 0 used" in stated.caveats


def test_caps_can_be_switched_off():
    off = {**CFG, "application_caps": {"read_postings": False, "companies": []}}
    used = [app(id=7, applied_at="2026-01-10"), app(id=8, applied_at="2026-02-20")]
    verdict = judge(job(description=CAPPED), used, off)
    assert verdict.decision == "recommend"
    assert not any("cap" in c for c in verdict.caveats)


# --- must-have stack gaps: caveats only --------------------------------------


GAPS = CFG["stack_gaps"]


@pytest.mark.parametrize("text, found", [
    ("Requirements\n- Expertise in Python", [("python", "- Expertise in Python")]),
    ("- Go experience is a must", [("go", "- Go experience is a must")]),
    ("- Proficient in one of Python or Kotlin",
     [("python", "- Proficient in one of Python or Kotlin"), ("kotlin", "- Proficient in one of Python or Kotlin")]),
    ("- Strong proficiency in Java, Python or Go", []),                  # a pick-one list he satisfies
    ("- We use Python and Terraform", []),                               # no requirement wording
    ("- Prior Python experience is helpful but not required", []),
    ("- Strong Kotlin or similar", []),
    ("- Become the go-to expert; go deep on strong fundamentals", []),
    ("Requirements\n- 3+ years\nNice to have\n- Strong Python\n- Expert Terraform", []),
    ("", []),
    (None, []),
])
def test_stack_gaps(text, found):
    assert recommend.stack_gaps(text, GAPS) == found


def test_stack_gaps_keeps_the_first_sentence_for_each_term():
    text = "- Expertise in Python\n- Strong Python skills required"
    assert recommend.stack_gaps(text, GAPS) == [("python", "- Expertise in Python")]


def test_a_stack_gap_is_a_caveat_never_a_hold_and_groups_terms_by_sentence():
    body = BODY + "\n- Proficient in one of Python or Kotlin\n- Terraform is a must\n- Go is required"
    verdict = judge(job(description=body))
    assert verdict.decision == "recommend"
    assert verdict.caveats == [
        "requires python, kotlin: 'Proficient in one of Python or Kotlin'",
        "requires terraform: 'Terraform is a must'",
    ]                                                                   # max_shown is 2


def test_a_long_requirement_is_cut_short_in_the_caveat():
    long = "- Expertise in Python " + "and a great many other things " * 6
    (note,) = recommend.stack_notes(job(description=long), CFG)
    assert note.endswith("…'") and len(note) < 125


def test_no_stack_terms_means_no_stack_caveats():
    assert recommend.stack_notes(job(description="- Expertise in Python"), {**CFG, "stack_gaps": {}}) == []


# --- senior signals: caveats only --------------------------------------------


def test_pay_start_reads_the_lowest_bottom_of_range():
    assert recommend.pay_start("NYC: $200,000 - $260,000. Remote: $190,000 - $240,000.") == 190000
    assert recommend.pay_start("A $10,000 bonus.") is None
    assert recommend.pay_ranges("$115-135K") == [(115000, 135000)]


def test_a_pay_band_that_starts_high_is_a_caveat_not_a_hold():
    verdict = judge(job(description="3+ years of experience. Pay $198,750 - $295,000."))
    assert verdict.decision == "recommend"
    assert "pay band starts at $198,750: reads senior" in verdict.caveats
    assert not any("reads senior" in c for c in judge(job()).caveats)


def test_duty_phrases_need_the_minimum_together():
    one = judge(job(description=BODY + " You will mentor interns."))
    two = judge(job(description=BODY + " You will mentor others and set technical direction."))
    assert not any(c.startswith("senior duties") for c in one.caveats)
    assert "senior duties: 'technical direction', 'mentor'" in two.caveats
    assert two.decision == "recommend"


def test_a_years_figure_the_scorer_did_not_read_is_a_caveat():
    body = BODY + " 5+ years in developer productivity is the core of the role."
    assert recommend.highest_years_asked(body) == 5
    assert "asks for 5+ years somewhere in the requirements" in judge(job(description=body)).caveats
    preferred = BODY + "\nNice to have\n- 8 years of leadership"
    assert recommend.highest_years_asked(preferred) == 3
    assert not any("years somewhere" in c for c in judge(job(description=preferred)).caveats)


def test_senior_signals_switch_off_at_zero():
    off = {**CFG, "senior_signals": {"pay_start": 0, "duty_min_hits": 0, "duty_phrases": ["mentor"], "years": 0}}
    body = "5+ years in a specialty. 3+ years of experience. You mentor and mentor. Pay $200,000 - $260,000."
    assert recommend.senior_notes(job(description=body), off, YEARS) == []


# --- the feed's already-tracked flag ------------------------------------------


def _twin(j, apps):
    """Scan and lookup must give one answer."""
    scanned = recommend.tracked_twin(j, apps, ALIASES)
    looked_up = recommend.tracked_twin(j, apps, ALIASES, recommend.twin_index(apps, ALIASES))
    assert scanned == looked_up
    return scanned


def test_twin_names_the_application_a_repost_repeats():
    twin = _twin(job(title="backend  Engineer"), [app()])
    assert twin == {
        "app_id": 7, "lane": "applied", "since": "2026-03-01", "kind": "role",
        "reason": "same role as application 7 (applied since 2026-03-01): "
                  "a repost or a second copy",
    }


def test_twin_is_none_for_another_title_or_another_company():
    assert _twin(job(title="Data Engineer"), [app()]) is None
    assert _twin(job(title="Backend Engineer", company="Globex"), [app()]) is None
    assert _twin(job(), []) is None


def test_twin_finds_a_second_copy_by_link_or_requisition_number():
    by_link = _twin(
        job(url="https://example.com/jobs/88/"),
        [app(title="Other", company="Globex", url="https://example.com/jobs/88")],
    )
    assert (by_link["kind"], by_link["reason"]) == (
        "posting", "same posting as application 7 (applied): the link matches"
    )
    by_req = _twin(
        job(url="https://boards.example.com/acme/jobs/R0139261"),
        [app(title="Other", company="Globex", url="https://example.com/careers/R0139261/apply")],
    )
    assert by_req["reason"] == "same posting as application 7 (applied): requisition 0139261 matches"


def test_twin_prefers_the_same_role_and_then_the_first_application_listed():
    apps = [
        app(id=9, title="Other", company="Globex", url="https://example.com/jobs/88"),
        app(id=8, title="Software Engineer"),
        app(id=7, title="Software Engineer", lane="rejected"),
    ]
    twin = _twin(job(url="https://example.com/jobs/88"), apps)
    assert (twin["kind"], twin["app_id"]) == ("role", 8)
