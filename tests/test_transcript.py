import json
import os
import shutil
import time

from tests.helpers import _REAL_TIME, FleetTestCase

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "transcripts")
CWD = "/work/myapp/.claude/worktrees/api"
SID = "11111111-2222-3333-4444-555555555555"


def assistant(text, stop):
    content = [{"type": "text", "text": text}] if text else [{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": content, "stop_reason": stop}})


class TranscriptTests(FleetTestCase):
    def put(self, fixture=None, text=None, cwd=CWD, sid=SID):
        from fleetlib import transcript
        path = transcript.path_for(cwd, sid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if fixture:
            shutil.copy(os.path.join(FIX, fixture), path)
        else:
            with open(path, "w") as f:
                f.write(text)
        return path

    def read(self):
        from fleetlib import transcript
        return transcript.read(CWD, SID)

    def test_path_is_under_claude_projects(self):
        from fleetlib import paths, transcript
        self.assertEqual(transcript.path_for(CWD, SID),
                         os.path.join(paths.claude_project_dir(CWD), SID + ".jsonl"))

    def test_missing(self):
        i = self.read()
        self.assertFalse(i.exists)
        self.assertIsNone(i.mtime)
        self.assertIsNone(i.last_text)
        self.assertFalse(i.last_is_final)
        self.assertEqual(i.subagents, [])

    def test_done_ignores_trailing_meta_records_and_blank_lines(self):
        self.put("done.jsonl")
        i = self.read()
        self.assertTrue(i.exists)
        self.assertGreater(i.mtime, 0)
        self.assertEqual(i.last_text, "Opened draft PR #13.")
        self.assertTrue(i.last_is_final)

    def test_asking(self):
        self.put("asking.jsonl")
        i = self.read()
        self.assertTrue(i.last_text.endswith("A or B?"))
        self.assertTrue(i.last_is_final)

    def test_tool_pending_keeps_last_text_but_is_not_final(self):
        self.put("tool_pending.jsonl")
        i = self.read()
        self.assertEqual(i.last_text, "Running the tests now.")
        self.assertFalse(i.last_is_final)

    def test_user_input_after_a_final_answer_resets_final(self):
        self.put("user_after_final.jsonl")
        i = self.read()
        self.assertEqual(i.last_text, "Opened draft PR #13.")
        self.assertFalse(i.last_is_final)

    def test_tool_result_after_tool_use_is_not_final(self):
        self.put("tool_result.jsonl")
        i = self.read()
        self.assertEqual(i.last_text, "Running the tests now.")
        self.assertFalse(i.last_is_final)

    def test_truncated_last_line_is_tolerated(self):
        self.put("truncated.jsonl")
        i = self.read()
        self.assertEqual(i.last_text, "Finished step one.")
        self.assertTrue(i.last_is_final)

    def test_text_blocks_are_concatenated(self):
        rec = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "One."}, {"type": "tool_use", "id": "t", "name": "X", "input": {}},
            {"type": "text", "text": " Two."}], "stop_reason": "end_turn"}}
        self.put(text=json.dumps(rec) + "\n")
        self.assertEqual(self.read().last_text, "One. Two.")

    def test_garbage_lines_and_odd_shapes_do_not_crash(self):
        self.put(text='not json\n[1,2]\n{"type":"assistant"}\n{"type":"assistant","message":"x"}\n'
                      '{"type":"assistant","message":{"content":"plain","stop_reason":"end_turn"}}\n')
        i = self.read()
        self.assertIsNone(i.last_text)

    def test_only_last_256kb_is_read(self):
        old = assistant("OLD TEXT", "end_turn")
        filler = assistant("x" * 1000, "tool_use")
        body = old + "\n" + (filler + "\n") * 300 + assistant("Newest.", "end_turn") + "\n"
        self.assertGreater(len(body), 256 * 1024)
        self.put(text=body)
        i = self.read()
        self.assertEqual(i.last_text, "Newest.")

    def test_window_start_mid_line_drops_partial_first_line(self):
        # the partial first line inside the window must not be parsed as a record
        tail = assistant("Kept.", "end_turn") + "\n"
        big = assistant("y" * (300 * 1024), "tool_use") + "\n"
        self.put(text=big + tail)
        self.assertEqual(self.read().last_text, "Kept.")

    def test_window_aligned_on_a_line_start_keeps_its_first_line(self):
        from fleetlib import transcript
        rec = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Aligned."}],
                                                "stop_reason": "end_turn"}}
        base = len(json.dumps(dict(rec, pad="")) + "\n")
        last = json.dumps(dict(rec, pad="p" * (transcript.TAIL_BYTES - base))) + "\n"
        self.assertEqual(len(last), transcript.TAIL_BYTES)
        self.put(text=assistant("Older.", "tool_use") + "\n" + last)
        self.assertEqual(self.read().last_text, "Aligned.")

    def test_subagents(self):
        path = self.put("done.jsonl")
        sub = os.path.join(path[:-len(".jsonl")], "subagents")
        os.makedirs(sub)
        with open(os.path.join(sub, "agent-a1.jsonl"), "w") as f:
            f.write(assistant("working", "tool_use") + "\n" + assistant("all done", "end_turn") + "\n")
        with open(os.path.join(sub, "agent-b2.jsonl"), "w") as f:
            f.write(assistant("working", "tool_use") + "\n" + '{"type":"ai-title"}\n')
        with open(os.path.join(sub, "agent-c3.jsonl"), "w") as f:
            f.write("")
        with open(os.path.join(sub, "notes.txt"), "w") as f:
            f.write("ignore")
        subs = {os.path.basename(s.path): s for s in self.read().subagents}
        self.assertEqual(sorted(subs), ["agent-a1.jsonl", "agent-b2.jsonl", "agent-c3.jsonl"])
        self.assertTrue(subs["agent-a1.jsonl"].finished)
        self.assertFalse(subs["agent-b2.jsonl"].finished)
        self.assertFalse(subs["agent-c3.jsonl"].finished)
        self.assertLess(abs(subs["agent-a1.jsonl"].mtime - _REAL_TIME()), 60)  # a file time is the real clock's
