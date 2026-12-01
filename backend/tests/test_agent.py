"""에이전트 오프라인 테스트 (LLM·재랭커 없이). 실제 가이드북 코퍼스 파일은 읽는다.

    cd backend && python -m unittest tests.test_agent -v
"""

from __future__ import annotations

import unittest

from app.agent import lexicon as L
from app.agent.docs import Guide, load_passages
from app.agent.frame import CHOICE_ALL, CHOICE_NONE, build_frame
from app.agent.judge import DENY, NO, OK, UNDECIDED, UNKNOWN, YES, Condition, aggregate, build_judgment
from app.agent.pipeline import Agent
from app.agent.retrieve import Evidence, Query, Retriever
from app.agent.verify import SAFETY, UNSUPPORTED_NUMBER, check
from app.rag.tokenize import tokenize

GUIDE = Guide(load_passages())


class OverlapScorer:
    """재랭커 대신: 질문과 겹치는 토큰 수."""

    def scored(self, question, passages):
        q = set(tokenize(question))
        s = [(p, float(len(q & set(tokenize(p.search_text()))))) for p in passages]
        return sorted(s, key=lambda x: -x[1])


class FakeLLM:
    def __init__(self, frame: dict, judges: list[dict]):
        self.frame, self.judges, self.seen = frame, list(judges), []

    def json(self, system, user, schema, name):
        self.seen.append((name, user))
        if name == "frame":
            return self.frame
        return self.judges.pop(0) if len(self.judges) > 1 else self.judges[0]


def page(n: int):
    return next(d for d in GUIDE.docs if d.page == n)


def frame_raw(**kw) -> dict:
    base = {
        "target_drugs": [], "prior_drugs": [], "diseases": [], "route": "", "population": "",
        "patient": {"present": False, "age": None, "facts": [], "history": []},
        "ask": "", "choice": CHOICE_NONE, "topics": [],
    }
    base.update(kw)
    return base


def judge_raw(conditions, verdict=YES, answer="", pages=(), enough=True, need_more=()) -> dict:
    return {"conditions": conditions, "verdict": verdict, "answer": answer, "pages": list(pages), "missing_info": [],
            "enough_evidence": enough, "need_more": list(need_more)}


MAYO = "Mayo score 6 to 12 and Endoscopy subscore ≥ 2"
UPA_ANC = "절대 중성구수(ANC) 1000 cells/mm^3 이상인 환자"  # p.52 린버크 체크리스트


def evidence_of(*pages: int) -> Evidence:
    ev = Evidence()
    ev.add([d for d in GUIDE.docs if d.page in pages])
    return ev


def cond(text, group, page, quote="", pv=None, th=None, op="", status=OK) -> dict:
    return {"condition": text, "group": group, "page": page, "quote": quote, "patient_value": pv, "threshold": th, "op": op, "status": status}


class LexiconTest(unittest.TestCase):
    def test_brand_and_korean_names(self):
        self.assertEqual(L.find_drugs("휴미라 쓰다 바꾼 크론병 환자"), ["Adalimumab"])
        self.assertEqual(L.find_drugs("램시마 SC와 린버크"), ["Infliximab", "Upadacitinib"])
        self.assertEqual(L.normalize_drug("우파다시티닙"), "Upadacitinib")

    def test_disease_abbrev_not_inside_scores(self):
        self.assertEqual(L.find_diseases("CDAI 260, PUCAI 45"), [])
        self.assertEqual(L.find_diseases("UC 환자, 크론병 아님"), ["CD", "UC"])

    def test_class_expands(self):
        self.assertEqual(L.normalize_drugs(["항TNF 억제제"]), ["Infliximab", "Adalimumab", "Golimumab"])


class DocsTest(unittest.TestCase):
    def test_kinds_from_titles(self):
        self.assertEqual(page(52).kind, "체크리스트")
        self.assertEqual(page(28).kind, "투약간격")
        self.assertEqual(page(58).kind, "재투여")
        self.assertEqual(page(9).kind, "모니터링")
        self.assertEqual(page(51).kind, "고시")

    def test_routes(self):
        self.assertEqual(GUIDE.route(page(35)), "IV")
        self.assertEqual(GUIDE.route(page(38)), "SC")
        self.assertEqual(GUIDE.route(page(44)), "IV/SC")

    def test_filter_keeps_untagged_and_drops_other_disease(self):
        got = {d.page for d in GUIDE.select(drugs=("Upadacitinib",), diseases=("UC",))}
        self.assertIn(51, got)
        self.assertIn(52, got)
        self.assertNotIn(50, got)
        self.assertIn(58, got)

    def test_related_follows_checklist_and_interval(self):
        got = {d.page for d in GUIDE.related([page(51)])}
        self.assertIn(52, got)
        self.assertIn(30, got)
        self.assertNotIn(58, got)
        self.assertIn(58, {d.page for d in GUIDE.related([page(51)], retreat=True)})

    def test_coverage_drugs(self):
        uc = GUIDE.coverage_drugs("UC")
        self.assertIn("Ozanimod", uc)
        self.assertNotIn("Ozanimod", GUIDE.coverage_drugs("CD"))


class JudgeTest(unittest.TestCase):
    def test_or_within_group_and_across(self):
        c = lambda g, s: Condition("x", g, None, "", None, None, "", s)
        self.assertEqual(aggregate([c("a", NO), c("a", OK), c("b", OK)]), YES)
        self.assertEqual(aggregate([c("a", NO), c("b", OK)]), DENY)
        self.assertEqual(aggregate([c("a", UNKNOWN), c("b", OK)]), UNDECIDED)
        self.assertEqual(aggregate([]), UNDECIDED)

    def test_code_recomputes_numbers(self):
        j = build_judgment(judge_raw([cond("ANC 1,000 이상", "ANC", 52, pv=900, th=1000, op=">=", status=OK)]), patient=True)
        self.assertEqual(j.conditions[0].status, NO)
        self.assertTrue(j.conditions[0].recomputed)
        self.assertEqual(j.verdict, DENY)
        self.assertEqual(j.llm_verdict, YES)

    def test_recompute_only_makes_stricter(self):
        # LLM이 미충족이라 맞게 판단하고 부호를 실제 관계로 적은 경우 ('5 < 6'): 충족으로 바꾸지 않는다
        j = build_judgment(judge_raw([cond("Mayo score 6 이상", "활성도", 51, pv=5, th=6, op="<", status=NO)], verdict=DENY), patient=True)
        self.assertEqual(j.conditions[0].status, NO)
        self.assertFalse(j.conditions[0].recomputed)
        self.assertEqual(j.verdict, DENY)

    def test_no_recompute_without_stated_threshold(self):
        # 숫자가 없는 조건에 LLM이 0 > 0을 채운 경우 (2026-12-01 시험에서 나옴): 그대로 둔다
        text = "보편적인 치료 약제에 대해 적정한 반응을 나타내지 않거나 내약성이 없는 경우"
        j = build_judgment(judge_raw([cond(text, "이전 치료", 26, quote=text, pv=0, th=0, op=">", status=OK)]), patient=True)
        self.assertEqual(j.conditions[0].status, OK)
        self.assertFalse(j.conditions[0].recomputed)
        self.assertEqual(j.verdict, YES)


class GroundTest(unittest.TestCase):
    """2026-12-01 시험: 다른 약의 ANC 기준, 지어낸 조건으로 '불가'가 나왔다."""

    def judged(self, conds, drug, *pages):
        return build_judgment(judge_raw(conds), patient=True, evidence=evidence_of(*pages), drugs=[drug])

    def test_own_checklist_number_counts(self):
        j = self.judged([cond("ANC 1,000 이상", "검사-ANC", 52, quote=UPA_ANC, pv=900, th=1000, op=">=")], "Upadacitinib", 51, 52)
        self.assertTrue(j.conditions[0].grounded)
        self.assertEqual(j.verdict, DENY)

    def test_other_drug_checklist_is_dropped(self):
        # 린버크 체크리스트의 ANC 기준을 Infliximab에 붙인 경우
        conds = [cond("Mayo 6 이상", "활성도", 36, quote=MAYO, pv=8, th=6, op=">="),
                 cond("ANC 1,000 이상", "검사-ANC", 52, quote=UPA_ANC, pv=900, th=1000, op=">=")]
        j = self.judged(conds, "Infliximab", 36, 52)
        self.assertTrue(j.conditions[0].grounded)
        self.assertFalse(j.conditions[1].grounded)
        self.assertEqual(j.verdict, YES)
        self.assertTrue(any("근거를 찾지 못한 조건 1개" in n for n in j.notes))

    def test_invented_quote_is_dropped(self):
        j = self.judged([cond("AUC 1,500 이상", "검사", 41, quote="AUC 1,500 이상", pv=1500, th=1500, op=">=", status=NO)], "Adalimumab", 41)
        self.assertFalse(j.conditions[0].grounded)
        self.assertEqual(j.verdict, UNDECIDED)

    def test_threshold_missing_from_quote_is_dropped(self):
        # 인용구는 쪽 제목인데 기준 숫자는 다른 데서 가져온 경우
        j = self.judged([cond("ANC 1,000 이상", "검사-ANC", 41, quote="Adalimumab UC", pv=900, th=1000, op=">=")], "Adalimumab", 41)
        self.assertFalse(j.conditions[0].grounded)

    def test_si_unit_matches(self):
        # 지셀레카 체크리스트는 'ANC 1x10^9 cells/L 미만'(= 1,000 cells/mm³)으로 적혀 있다
        q = "절대 중성구수(ANC) 1x10^9 cells/L 미만"
        j = self.judged([cond("ANC 1,000 cells/mm³ 이상", "검사-ANC", 49, quote=q, pv=900, th=1000, op=">=")], "Filgotinib", 48, 49)
        self.assertTrue(j.conditions[0].grounded)
        self.assertEqual(j.verdict, DENY)

    def test_slightly_reworded_quote_counts(self):
        # 2026-12-01 튜닝용 시험: 원문 '활성크론병(크론병 활성도(CDAI) 220이상'을 몇 글자 줄여 옮김
        q = "가) 보편적인 치료(2가지 이상의 약제: 코르티코스테로이드제나 면역억제제 등)에 반응이 없거나 내약성이 없는 경우 또는 이러한 치료법이 금기인 중등도-중증의 활성크론병(CDAI) 220이상"
        j = self.judged([cond("CDAI 220 이상", "활성도", 35, quote=q, pv=219, th=220, op=">=")], "Infliximab", 35)
        self.assertTrue(j.conditions[0].grounded)
        self.assertEqual(j.verdict, DENY)

    def test_quote_with_ellipsis_and_numbering(self):
        q = "1) 투여대상 Corticosteroid나 6-Mercaptopurine ... 중등도-중증의 궤양성 대장염 환자"
        j = self.judged([cond("보편적 치료에 반응 없음", "이전 치료", 51, quote=q)], "Upadacitinib", 51)
        self.assertTrue(j.conditions[0].grounded)


class VerifyTest(unittest.TestCase):
    def test_safety_requires_checklist(self):
        ev = Evidence()
        ev.add([page(51)])
        j = build_judgment(judge_raw([cond("Mayo 6 이상", "활성도", 51, status=OK)]), patient=True)
        issues = check(j, ev, "질문", drugs=["Upadacitinib"], diseases=["UC"], guide=GUIDE)
        safety = [i for i in issues if i.kind == SAFETY]
        self.assertTrue(safety)
        self.assertEqual(safety[0].fix.kinds, ("체크리스트",))

    def test_unsupported_number(self):
        ev = Evidence()
        ev.add([page(51)])
        j = build_judgment(judge_raw([], verdict="해당 없음", answer="최대 987일까지 처방한다"), patient=False)
        kinds = {i.kind for i in check(j, ev, "질문", drugs=[], diseases=[], guide=GUIDE)}
        self.assertIn(UNSUPPORTED_NUMBER, kinds)


class PipelineTest(unittest.TestCase):
    def make(self, frame, judges):
        llm = FakeLLM(frame, judges)
        return Agent(GUIDE, Retriever(GUIDE, OverlapScorer()), llm), llm

    def test_patient_question_brings_checklist_and_code_overrides(self):
        q = "궤양성 대장염 45세 남성, Mayo score 6, ANC 900 cells/mm³. 린버크 급여되나?"
        frame = frame_raw(target_drugs=["린버크"], diseases=["UC"],
                          patient={"present": True, "age": 45, "facts": [{"name": "ANC", "value": 900, "unit": "cells/mm³", "text": "ANC 900"}], "history": []},
                          ask="이 환자에게 이 약이 급여되는가")
        j = judge_raw([cond("Mayo 6 이상", "활성도", 51, quote=MAYO, status=OK),
                       cond("ANC 1,000 이상", "검사-ANC", 52, quote=UPA_ANC, pv=900, th=1000, op=">=", status=OK)],
                      answer="급여된다", pages=[51, 52])
        agent, llm = self.make(frame, [j])
        res = agent.run(q)
        r = res.results[0]
        self.assertIn(52, r.evidence_pages)          # 관련 쪽 도구가 체크리스트를 붙임
        self.assertEqual(r.judgment.verdict, DENY)   # 코드가 숫자 비교로 뒤집음
        self.assertIn("판정: 불가", res.answer)
        self.assertEqual([n for n, _ in llm.seen], ["frame", "judge"])

    def test_choose_all_fans_out_per_drug(self):
        q = "궤양성 대장염 환자에게 쓸 수 있는 약을 모두 알려줘"
        frame = frame_raw(diseases=["UC"], choice=CHOICE_ALL, ask="급여되는 약")
        agent, llm = self.make(frame, [judge_raw([cond("x", "a", None, status=UNKNOWN)], verdict=UNDECIDED)])
        res = agent.run(q)
        self.assertEqual([r.sub.drugs[0] for r in res.results], GUIDE.coverage_drugs("UC"))
        self.assertEqual(len(llm.seen), 1 + len(res.results))

    def test_choose_all_without_patient_lists_each_drug(self):
        q = "궤양성 대장염에 급여되는 약을 모두 알려줘"
        frame = frame_raw(diseases=["UC"], choice=CHOICE_ALL, ask="급여되는 약")
        agent, _ = self.make(frame, [judge_raw([], verdict="해당 없음", answer="급여 기준이 있다")])
        res = agent.run(q)
        drugs = GUIDE.coverage_drugs("UC")
        self.assertIn(f"해당 없음 {len(drugs)}개", res.answer)
        for drug in drugs:
            self.assertIn(f"- 해당 없음: {drug} — 급여 기준이 있다", res.answer)

    def test_need_more_triggers_one_retry_only(self):
        q = "Adalimumab 처방 기간은?"
        frame = frame_raw(target_drugs=["Adalimumab"], ask="처방 기간", topics=["처방 기간"])
        more = judge_raw([], verdict="해당 없음", enough=False, need_more=[{"drug": "Adalimumab", "disease": "", "kind": "재투여", "query": ""}])
        agent, llm = self.make(frame, [more, more])
        res = agent.run(q)
        self.assertTrue(res.results[0].retried)
        self.assertEqual([n for n, _ in llm.seen], ["frame", "judge", "judge"])

    def test_untagged_question_finds_monitoring(self):
        q = "분변 칼프로텍틴 검사는 언제 급여되나?"
        frame = frame_raw(ask="분변 칼프로텍틴 급여 기준", topics=["분변 칼프로텍틴"])
        agent, _ = self.make(frame, [judge_raw([], verdict="해당 없음", answer="…")])
        res = agent.run(q)
        self.assertIn(6, res.results[0].evidence_pages)

    def test_frame_keeps_prior_drugs_out_of_targets(self):
        f = build_frame("항TNF 억제제 실패한 크론병 환자, Ustekinumab 되나?",
                        frame_raw(prior_drugs=["항TNF 억제제"], patient={"present": True, "age": None, "facts": [], "history": []}))
        self.assertEqual(f.target_drugs, ["Ustekinumab"])
        self.assertEqual(f.diseases, ["CD"])
        self.assertEqual(f.prior_drugs, ["Infliximab", "Adalimumab", "Golimumab"])


if __name__ == "__main__":
    unittest.main()
