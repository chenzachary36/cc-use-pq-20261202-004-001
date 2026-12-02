"""核对未认领咨询补领的线索保管、两方复核、代次竞争与隐私边界。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from marketdesk import files, terminal
from marketdesk.httpd import Server
from marketdesk.reissues import REISSUE_TTL
from marketdesk.contracts import Refusal
from threading import Thread
from support import CASE, Scenario


class Reissues(Scenario):
    def recorded_with_clue(self, cid=CASE, clue="synthetic-clue-alpha", topic="extension"):
        return self.action("desk-clerk", "record-consultation",
                           {"code": cid, "topic": topic, "clue": clue})

    def open_reissue(self, owner="resident-alpha", cid=CASE, code="reissue-one",
                     clue="synthetic-clue-alpha"):
        return self.action(owner, "request-reissue",
                           {"reissue": code, "consultation": cid, "clue": clue})

    def two_party_issue(self, code="reissue-one", *, clerk="desk-clerk", counter="counter-clerk"):
        self.action(clerk, "confirm-reissue-booth", {"reissue": code}, "booth-confirm")
        return self.action(counter, "confirm-reissue-review", {"reissue": code}, "cross-review")

    def collect_card(self, owner="resident-alpha", code="reissue-one"):
        return self.action(owner, "collect-reissue-card", {"reissue": code}, "pickup-card")

    def test_clue_is_never_echoed_and_requests_keep_only_its_keyed_digest(self):
        slip = self.recorded_with_clue()
        self.assertNotIn("clue", slip)
        self.assertNotIn("clue_hash", slip)
        listing = self.action("desk-clerk", "list-consultations", {})
        self.assertNotIn("clue_hash", listing["items"][0])
        view = self.action("desk-clerk", "view-consultation", {"consultation": CASE})
        self.assertNotIn("clue_hash", view)
        self.open_reissue()
        with self.database.transaction() as db:
            stored = db.execute("SELECT details FROM audit WHERE action='reissue_requested'").fetchone()
            requests = [r["digest"] for r in db.execute("SELECT digest FROM requests")]
            clue_rows = db.execute("SELECT clue_hash FROM consultations").fetchall()
        self.assertNotIn("synthetic-clue-alpha", stored["details"])
        self.assertTrue(all("synthetic-clue-alpha" not in value for value in requests))
        self.assertTrue(all(row["clue_hash"] for row in clue_rows))
        self.assertTrue(self.desk.inspect()["ok"])

    def test_two_independent_offices_must_both_confirm_the_same_request(self):
        self.recorded_with_clue()
        self.open_reissue()
        pending = self.action("resident-alpha", "view-reissue", {"reissue": "reissue-one"})
        self.assertEqual(pending["state"], "awaiting_booth")
        # 原摊位之外的人不能做第一核对；同片区另一机构不能代做摊位核对
        self.error("forbidden", self.action, "counter-clerk", "confirm-reissue-booth",
                   {"reissue": "reissue-one"})
        self.error("forbidden", self.action, "drawing-reviewer", "confirm-reissue-booth",
                   {"reissue": "reissue-one"})
        booth = self.action("desk-clerk", "confirm-reissue-booth", {"reissue": "reissue-one"}, "booth-confirm")
        self.assertEqual(booth["stage"], "awaiting_review")
        # 原摊位、同片区核验员、异片区摊位都不能做跨机构复核
        self.error("forbidden", self.action, "second-clerk", "confirm-reissue-review",
                   {"reissue": "reissue-one"})
        self.error("forbidden", self.action, "neighbor-clerk", "confirm-reissue-review",
                   {"reissue": "reissue-one"})
        self.error("forbidden", self.action, "desk-coordinator", "confirm-reissue-review",
                   {"reissue": "reissue-one"})
        issued = self.action("counter-clerk", "confirm-reissue-review",
                             {"reissue": "reissue-one"}, "cross-review")
        self.assertEqual(issued["stage"], "issued")
        self.assertNotIn("applicant", issued)
        # 任一环节重复提交都不能再次出卡（代次已推进时先报代次错位）
        self.error("reissue_generation", self.action, "desk-clerk", "confirm-reissue-booth",
                   {"reissue": "reissue-one"})
        self.error("reissue_generation", self.action, "counter-clerk", "confirm-reissue-review",
                   {"reissue": "reissue-one"}, "cross-review-again")
        report = self.desk.inspect()
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["reissues"], 1)

    def test_reissue_without_independent_clue_or_with_wrong_clue_is_refused(self):
        self.action("desk-clerk", "record-consultation", {"code": CASE, "topic": "extension"})
        self.error("clue_mismatch", self.open_reissue)
        self.recorded_with_clue("clued-consult", clue="synthetic-clue-beta")
        self.error("clue_mismatch", self.open_reissue, cid="clued-consult",
                   clue="another-guess-text")
        self.error("clue", self.open_reissue, cid="clued-consult", clue="short")
        # 未登记咨询与已认领咨询同样不暴露线索接口
        self.error("not_found", self.open_reissue, cid="missing-consult")
        self.assertEqual(self.action("resident-alpha", "list-reissues", {})["items"], [])

    def test_original_card_claim_wins_while_reissue_waits_and_hides_owner(self):
        slip = self.recorded_with_clue()
        self.open_reissue(owner="resident-beta", code="beta-request")
        booth_queue = self.action("desk-clerk", "booth-reissue-queue", {})
        self.assertEqual({item["reissue"] for item in booth_queue["items"]}, {"beta-request"})
        self.assertNotIn("applicant", booth_queue["items"][0])
        # 补领等待期间原卡仍可被普通匿名流程认领；原卡先成功则补领不得改动归属
        outcome = self.action("resident-alpha", "claim-consultation",
                              {"consultation": CASE, "claim_card": slip["claim_card"]}, "normal-claim")
        self.assertEqual(outcome["case"], CASE)
        result = self.action("resident-beta", "view-reissue", {"reissue": "beta-request"})
        self.assertEqual(result["state"], "superseded")
        self.assertEqual(result["reason"], "consultation_claimed")
        self.assertNotIn("claimed_by", str(result))
        # 补领申请人无法从任何可见结果得知认领人，两方窗口也不再提供该申请
        self.error("not_found", self.action, "resident-beta", "view-case", {"case": CASE})
        self.error("not_found", self.action, "resident-gamma", "view-reissue",
                   {"reissue": "beta-request"})
        self.error("reissue_generation", self.action, "desk-clerk", "confirm-reissue-booth",
                   {"reissue": "beta-request"})
        self.assertTrue(self.desk.inspect()["ok"])

    def test_reissue_first_invalidates_original_card_and_other_requests(self):
        self.recorded_with_clue()
        self.open_reissue(owner="resident-beta", code="beta-request")
        self.two_party_issue("beta-request")
        # 出卡后原卡立即失效，普通匿名流程无法再用原代次认领
        from marketdesk.consultations import card_for
        original_card = card_for(self.key, CASE, 1)
        self.error("not_found", self.action, "resident-alpha", "claim-consultation",
                   {"consultation": CASE, "claim_card": original_card})
        picked = self.collect_card(owner="resident-beta", code="beta-request")
        self.assertEqual(picked["generation"], 2)
        # 补发的卡只许申请补领的居民认领
        self.error("forbidden", self.action, "resident-alpha", "claim-consultation",
                   {"consultation": CASE, "claim_card": picked["claim_card"]})
        accepted = self.action("resident-beta", "claim-consultation",
                               {"consultation": CASE, "claim_card": picked["claim_card"]}, "bound-claim")
        self.assertEqual(accepted["version"], 1)
        self.assertEqual(self.desk.inspect()["counts"]["cases"], 1)

    def test_reissued_card_is_bound_to_applicant_and_old_generation_becomes_invalid(self):
        slip = self.recorded_with_clue()
        self.open_reissue()
        self.two_party_issue()
        # 出卡结果不含卡值，必须由本人领取
        self.error("forbidden", self.collect_card, owner="resident-beta")
        picked = self.collect_card()
        self.assertEqual(picked["generation"], 2)
        self.assertNotEqual(picked["claim_card"], slip["claim_card"])
        again = self.collect_card()
        self.assertEqual(again, picked)
        # 原卡代次已失效
        self.error("not_found", self.action, "resident-alpha", "claim-consultation",
                   {"consultation": CASE, "claim_card": slip["claim_card"]})
        # 其他居民即使拿到新卡也不能认领：补发卡只许申请人认领
        self.error("forbidden", self.action, "resident-beta", "claim-consultation",
                   {"consultation": CASE, "claim_card": picked["claim_card"]})
        accepted = self.action("resident-alpha", "claim-consultation",
                               {"consultation": CASE, "claim_card": picked["claim_card"]}, "bound-claim")
        self.assertEqual(accepted["version"], 1)
        self.assertEqual(self.desk.inspect()["counts"]["cases"], 1)

    def test_sibling_reissue_requests_fail_together_once_one_card_is_issued(self):
        self.recorded_with_clue()
        first = self.open_reissue(owner="resident-alpha", code="alpha-request")
        second = self.open_reissue(owner="resident-beta", code="beta-request")
        self.assertEqual(first["generation"], second["generation"])
        self.two_party_issue("alpha-request")
        picked = self.collect_card(code="alpha-request")
        beta = self.action("resident-beta", "view-reissue", {"reissue": "beta-request"})
        self.assertEqual(beta["state"], "superseded")
        self.assertEqual(beta["reason"], "other_reissue_issued")
        # 失效申请的两方窗口都不再提供操作事实
        self.assertEqual(
            [item for item in self.action("desk-clerk", "booth-reissue-queue",
                                          {"state": "awaiting_booth"})["items"]], [])
        self.assertEqual(
            [item for item in self.action("counter-clerk", "review-reissue-queue",
                                          {"state": "awaiting_review"})["items"]], [])
        self.error("reissue_generation", self.action, "desk-clerk", "confirm-reissue-booth",
                   {"reissue": "beta-request"})
        # 同一居民同一咨询已有在办申请时拒绝重复登记
        self.open_reissue(owner="resident-gamma", code="gamma-request")
        self.error("reissue_already_open", self.action, "resident-gamma", "request-reissue",
                   {"reissue": "gamma-again", "consultation": CASE, "clue": "synthetic-clue-alpha"})
        # 当前可用卡与办理历史一致
        self.assertTrue(picked["claim_card"])
        self.assertTrue(self.desk.inspect()["ok"])

    def test_withdrawal_and_timeout_leave_original_card_intact(self):
        slip = self.recorded_with_clue()
        self.open_reissue(code="will-withdraw")
        withdrawn = self.action("resident-alpha", "withdraw-reissue", {"reissue": "will-withdraw"})
        self.assertEqual(withdrawn["state"], "withdrawn")
        self.error("reissue_stage", self.action, "desk-clerk", "confirm-reissue-booth",
                   {"reissue": "will-withdraw"})
        # 撤回后可以重新申请
        self.open_reissue(code="will-expire")
        self.tokens.clear()
        self.clock.advance(REISSUE_TTL)
        # 管理清理把等待中的补领置为超时；超时不改动原卡
        clean = self.desk.clean()
        self.assertIn("will-expire", clean["expired_reissues"])
        timed = self.action("resident-alpha", "view-reissue", {"reissue": "will-expire"})
        self.assertEqual(timed["state"], "expired")
        self.error("reissue_stage", self.action, "desk-clerk", "confirm-reissue-booth",
                   {"reissue": "will-expire"})
        # 原卡仍在有效期内，普通认领不受影响
        self.clock.advance(1)
        claim = self.action("resident-alpha", "claim-consultation",
                            {"consultation": CASE, "claim_card": slip["claim_card"]}, "after-wait")
        self.assertEqual(claim["case"], CASE)
        self.assertTrue(self.desk.inspect()["ok"])

    def test_revision_or_discard_of_consultation_closes_pending_reissues(self):
        slip = self.recorded_with_clue()
        self.open_reissue(code="pending-request")
        rotated = self.action("desk-clerk", "revise-consultation", {
            "consultation": CASE, "topic": "rebuild", "previous_card": slip["claim_card"],
        }, "rotate-while-waiting")
        self.assertEqual(rotated["generation"], 2)
        row = self.action("resident-alpha", "view-reissue", {"reissue": "pending-request"})
        self.assertEqual(row["state"], "superseded")
        self.assertEqual(row["reason"], "consultation_revised")
        # 新一轮补领会绑定当前代次；撤回咨询后在办补领随即失效且无法再申请
        self.open_reissue(code="stale-generation")
        self.action("desk-clerk", "discard-consultation", {"consultation": CASE})
        row = self.action("resident-alpha", "view-reissue", {"reissue": "stale-generation"})
        self.assertEqual(row["state"], "superseded")
        self.assertEqual(row["reason"], "consultation_discarded")
        self.error("not_found", self.action, "resident-alpha", "request-reissue",
                   {"reissue": "after-discard", "consultation": CASE, "clue": "synthetic-clue-alpha"})
        self.assertTrue(self.desk.inspect()["ok"])

    def test_queue_windows_show_only_the_facts_each_role_may_check(self):
        self.recorded_with_clue()
        self.open_reissue(owner="resident-alpha", code="alpha-request")
        self.open_reissue(owner="resident-beta", code="beta-request")
        booth = self.action("desk-clerk", "booth-reissue-queue", {})
        self.assertEqual({item["consultation"] for item in booth["items"]}, {CASE})
        for item in booth["items"]:
            self.assertNotIn("applicant", item)
            self.assertNotIn("clue_hash", item)
        # 摊位清单对异片区和同片区其他机构都不可见
        self.assertEqual(self.action("counter-clerk", "booth-reissue-queue", {})["items"], [])
        self.assertEqual(self.action("neighbor-clerk", "booth-reissue-queue", {})["items"], [])
        self.action("desk-clerk", "confirm-reissue-booth", {"reissue": "alpha-request"}, "ab1")
        self.action("desk-clerk", "confirm-reissue-booth", {"reissue": "beta-request"}, "ab2")
        review = self.action("counter-clerk", "review-reissue-queue", {})
        self.assertEqual({item["reissue"] for item in review["items"]}, {"alpha-request", "beta-request"})
        for item in review["items"]:
            self.assertNotIn("applicant", item)
            self.assertNotIn("clue_hash", item)
            self.assertEqual(item["booth"], "demo-stall")
        self.assertEqual(self.action("neighbor-clerk", "review-reissue-queue", {})["items"], [])
        # 居民只看到自己的办理历史
        mine = self.action("resident-alpha", "list-reissues", {})
        self.assertEqual([item["reissue"] for item in mine["items"]], ["alpha-request"])

    def test_claim_and_cross_office_review_are_serialized_to_one_outcome(self):
        slip = self.recorded_with_clue()
        self.open_reissue()
        self.action("desk-clerk", "confirm-reissue-booth", {"reissue": "reissue-one"}, "booth-go")
        gate = Barrier(2)

        def issue():
            gate.wait(timeout=3)
            try:
                return self.action("counter-clerk", "confirm-reissue-review",
                                   {"reissue": "reissue-one"}, "racing-review")
            except Refusal as exc:
                return exc.code

        def claim():
            gate.wait(timeout=3)
            try:
                return self.action("resident-alpha", "claim-consultation",
                                   {"consultation": CASE, "claim_card": slip["claim_card"]}, "racing-claim")
            except Refusal as exc:
                return exc.code

        with ThreadPoolExecutor(2) as workers:
            answers = list(workers.map(lambda fn: fn(), (issue, claim)))
        self.assertEqual(len(answers), 2)
        issued = [a for a in answers if isinstance(a, dict) and a.get("stage") == "issued"]
        claims = [a for a in answers if isinstance(a, dict) and a.get("case") == CASE]
        self.assertEqual(len(issued) + len(claims), 1)
        if issued:
            self.assertIn("not_found", answers)
            picked = self.collect_card()
            self.assertEqual(picked["generation"], 2)
        else:
            self.assertIn("reissue_generation", answers)
            self.assertEqual(self.desk.inspect()["counts"]["cases"], 1)
        self.assertTrue(self.desk.inspect()["ok"])

    def test_replay_of_same_reissue_request_keeps_a_single_application(self):
        self.recorded_with_clue()
        body = {"reissue": "replay-one", "consultation": CASE, "clue": "synthetic-clue-alpha"}
        first = self.action("resident-alpha", "request-reissue", body, "fixed-reissue-request")
        second = self.action("resident-alpha", "request-reissue", body, "fixed-reissue-request")
        self.assertEqual(first, second)
        self.assertEqual(len(self.action("resident-alpha", "list-reissues", {})["items"]), 1)
        # 同请求编号更换线索内容会被拒绝
        self.error("request_reused", self.action, "resident-alpha", "request-reissue",
                   body | {"clue": "synthetic-clue-gamma"}, "fixed-reissue-request")

    def test_successive_reissues_keep_current_card_and_history_consistent(self):
        self.recorded_with_clue()
        self.open_reissue(code="first-request")
        self.two_party_issue("first-request")
        first_card = self.collect_card(code="first-request")
        self.assertEqual(first_card["generation"], 2)
        # 补发的卡再次遗失：在其被认领前可凭同一条线索再次申请补领
        again = self.action("resident-alpha", "request-reissue",
                            {"reissue": "second-request", "consultation": CASE,
                             "clue": "synthetic-clue-alpha"})
        self.assertEqual(again["generation"], 2)
        self.action("desk-clerk", "confirm-reissue-booth", {"reissue": "second-request"}, "booth-second")
        self.action("counter-clerk", "confirm-reissue-review", {"reissue": "second-request"}, "review-second")
        second_card = self.action("resident-alpha", "collect-reissue-card",
                                  {"reissue": "second-request"}, "pickup-second")
        self.assertEqual(second_card["generation"], 3)
        self.assertNotEqual(first_card["claim_card"], second_card["claim_card"])
        # 历史补领仍可查，当前只有一张可用卡且代次连续
        history = self.action("resident-alpha", "list-reissues", {})
        states = {item["reissue"]: item["state"] for item in history["items"]}
        self.assertEqual(states, {"first-request": "issued", "second-request": "issued"})
        with self.database.transaction() as db:
            current = db.execute("SELECT state,card_generation,card_hash FROM consultations").fetchone()
        self.assertEqual(current["state"], "open")
        self.assertEqual(current["card_generation"], 3)
        self.assertTrue(self.desk.inspect()["ok"])
        # 前两代卡都无法认领，只有最新补发卡可由申请人认领
        from marketdesk.consultations import card_for
        self.error("not_found", self.action, "resident-alpha", "claim-consultation",
                   {"consultation": CASE, "claim_card": card_for(self.key, CASE, 1)})
        self.error("not_found", self.action, "resident-alpha", "claim-consultation",
                   {"consultation": CASE, "claim_card": first_card["claim_card"]})
        accepted = self.action("resident-alpha", "claim-consultation",
                               {"consultation": CASE, "claim_card": second_card["claim_card"]}, "chain-claim")
        self.assertEqual(accepted["version"], 1)
        self.assertEqual(self.desk.inspect()["counts"]["cases"], 1)


class ReissueTerminal(Scenario):
    def setUp(self):
        super().setUp()
        self.server = Server(0, self.desk)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.shutdown)
        self.port = self.server.server_port

    def shutdown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def actual_session(self, who):
        client = terminal.Client(self.port)
        result = client.post("/v1/session", {"code": who, "password": self.passwords[who]})
        client.bearer = result["session"]
        client.post("/v1/recheck", {"password": self.passwords[who]})
        return client, terminal.SessionFile(who, result["session"], result["expires"], self.port)

    def cli(self, session, *arguments):
        parser = terminal.options()
        args = parser.parse_args(["--port", str(self.port), "--session", str(session), *arguments])
        return terminal.terminal(args)

    def test_terminal_keeps_clue_and_cards_in_private_files(self):
        _, clerk = self.actual_session("desk-clerk")
        _, resident = self.actual_session("resident-alpha")
        _, counter = self.actual_session("counter-clerk")
        host = self.root / "clerk.session"
        own = self.root / "resident.session"
        peer = self.root / "counter.session"
        files.write_document(host, clerk.record())
        files.write_document(own, resident.record())
        files.write_document(peer, counter.record())
        clue_file = self.root / "clue.json"
        files.write_document(clue_file, {"clue": "synthetic-clue-alpha"})
        card_file = self.root / "original.card"
        printed = self.cli(host, "print-card", "print-reissue-case", CASE, "extension",
                           str(card_file), "--clue", str(clue_file))
        self.assertNotIn("claim_card", printed)
        self.assertEqual(card_file.stat().st_mode & 0o777, 0o600)
        request_doc = self.root / "reissue-request.json"
        files.write_document(request_doc, {"reissue": "reissue-term", "consultation": CASE,
                                           "clue": "synthetic-clue-alpha"})
        self.error("private_output_required", self.cli, own, "call", "request-reissue",
                   "blocked-generic", str(request_doc))
        self.cli(own, "request-reissue", "term-request", "reissue-term", CASE, str(clue_file))
        self.cli(host, "confirm-reissue-booth", "term-booth", "reissue-term")
        self.cli(peer, "confirm-reissue-review", "term-review", "reissue-term")
        pickup_file = self.root / "reissued.card"
        picked = self.cli(own, "collect-reissue-card", "term-pickup", "reissue-term", str(pickup_file))
        self.assertNotIn("claim_card", picked)
        self.assertEqual(pickup_file.stat().st_mode & 0o777, 0o600)
        new_card = files.read_document(pickup_file)
        self.assertEqual(new_card["generation"], 2)
        old_card = files.read_document(card_file)
        self.assertNotEqual(old_card["claim_card"], new_card["claim_card"])
        self.error("file_exists", self.cli, own, "collect-reissue-card", "term-pickup-again",
                   "reissue-term", str(pickup_file))
        history = self.cli(own, "list-reissues")
        self.assertEqual(history["items"][0]["reissue"], "reissue-term")
