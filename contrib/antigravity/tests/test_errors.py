"""Every end that is not a success is an error answer in agy's own words; and thinking tokens in the usage."""
from .agykit import MODEL, Scratch, shim


class Errors(Scratch):
    def failed(self, fixture):
        run, code = self.run_worker(fixture)
        self.assertEqual((code, run["subtype"], run["is_error"]), (1, "error_during_execution", True))
        self.assertTrue(run["result"].startswith("Antigravity: "), run["result"])
        self.assertEqual(run["session_id"], self.sid)
        return run

    def test_not_signed_in(self):
        run = self.failed("not_signed_in.jsonl")
        # the last lines of stderr: a system's python may write its own notes before agy's words
        self.assertTrue(run["result"].endswith("Error: authentication required. Run 'agy' to log in, then retry."),
                        run["result"])
        self.assertNotIn("antigravity_conversation_id", run)

    def test_a_result_with_status_error(self):
        run = self.failed("deadline.jsonl")
        self.assertIn("model call timed out", run["result"])
        self.assertIn("DEADLINE_EXCEEDED", run["result"])

    def test_the_agy_error_line_when_the_result_has_no_error(self):
        run = self.failed("deadline_no_error.jsonl")
        self.assertEqual(run["result"], "Antigravity: model call timed out")

    def test_success_with_an_empty_response_is_an_error(self):
        run = self.failed("empty_response.jsonl")
        self.assertIn("run ended with no output", run["result"])
        self.assertIn(MODEL, run["modelUsage"])

    def test_status_error_with_a_response_at_exit_0_is_an_error(self):
        run = self.failed("status_error_with_response.jsonl")
        self.assertEqual(run["result"], "Antigravity: print timeout")

    def test_exit_1_after_a_success_with_a_response_is_an_error(self):
        run = self.failed("exit_1_after_success.jsonl")
        self.assertTrue(run["result"].endswith("crashed late"), run["result"])

    def test_words_when_agy_said_nothing(self):
        self.assertEqual(shim.error_words(None, "", ["not json", "nor this"]), "not json\nnor this")
        self.assertEqual(shim.error_words({"error": {"message": "boom"}}, "AGY_ERROR: x", []), "boom")
        self.assertEqual(shim.error_words(None, "AGY_ERROR: not json\n", []), "not json")
        self.assertEqual(shim.error_words(None, "", []), "")


class Thinking(Scratch):
    def test_thinking_outside_the_total_is_added(self):
        run, code = self.run_worker("thinking_outside.jsonl")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(run["modelUsage"][MODEL]["outputTokens"], 217 + 50)

    def test_thinking_inside_the_total_is_not(self):
        run, code = self.run_worker("thinking_inside.jsonl")
        self.assertEqual(code, 0, self.err)
        self.assertEqual(run["modelUsage"][MODEL]["outputTokens"], 217)
        self.assertEqual(run["modelUsage"][MODEL]["inputTokens"], 11250 - 6865)
