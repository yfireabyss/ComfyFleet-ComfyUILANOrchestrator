# -*- coding: utf-8 -*-
"""H3 官方六段式提示词结构审核测试（旧代码在散文样例下会失败）。"""
import os, sys, json, urllib.request, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'mcp'))
import h3_prompt_check as C

GOOD = """subject_definitions:
<Subject 1> is the blue-haired woman in <Picture 1>, with long dark-blue hair and a deep-blue jacket; her identity comes from <Picture 1>, and her motion and blocking come from <Video 1>.
<Subject 2> is the short brown-haired woman in <Picture 2>, with a red scarf; her identity comes from <Picture 2>, and her motion and blocking come from <Video 1>.
<Picture 3> is the scene composition anchor, showing mossy stone steps under flat overcast daylight.
<Video 1> is the white-model structural reference providing camera movement, cuts, blocking and temporal structure; its visual appearance is not copied.
<Audio 1> is the synchronized audio track of <Video 1> and is reused in the target video.

summary:
[reference generation + audio reuse] <Subject 1> and <Subject 2> talk on the mossy steps. <Video 1> supplies camera and blocking, <Picture 3> anchors the environment, and <Audio 1> drives lip sync.

retention_analysis:
<Subject 1> (appears in [Shot 1], [Shot 2]): fully_preserved - blue hair, deep-blue jacket preserved; motion follows <Video 1>.
<Subject 2> (appears in [Shot 1]): fully_preserved - red scarf and identity preserved.
<Picture 3> (scene anchor for [Shot 1]): fully_preserved - mossy stone steps retained.
<Video 1> (camera, blocking, cuts and timing): fully_preserved - camera and cut points followed exactly.
<Audio 1>: fully_copy - <Audio 1> is reused 1:1 as the synchronized audio track.

detailed_description:
The target video is photorealistic under flat overcast daylight, matching <Picture 3> and following <Video 1>.
[Shot 1] Medium shot, static, <Subject 1> stands calmly at the foot of the mossy steps, looking upward, one hand resting at her side. She watches <Subject 2> begin to ascend, her expression composed and slightly wary. Soft overcast light falls evenly across the stone and the hydrangeas beside the steps, with no harsh shadows. The camera holds a steady, unhurried framing that keeps <Subject 1> slightly left of center while the upper stairs remain open for <Subject 2> to enter. Quiet outdoor garden ambience continues beneath the synchronized track from <Audio 1>. <Subject 1> (S1) says in a calm, measured voice, <d>[Chinese] 一步一步地爬到最高！</d> Her lips open and close naturally on each syllable, and she closes her mouth as the line ends, keeping her eyes fixed on the steps above.
[Shot 2] At 00:03.200, the shot cuts to a wide static view from the summit looking down the mossy stone steps. <Subject 2> stands tall at the top with her head lifted and her chest rising, while <Subject 1> remains small at the foot of the stairs, still looking up. Hydrangeas and bare winter branches frame both subjects, and the flat overcast daylight stays consistent with <Picture 3>. <Audio 1> continues without interruption across the cut, preserving the exact rhythm of the original synchronized soundtrack.

overall_soundscape: Quiet outdoor garden ambience with soft wind through bare branches and distant birdsong continues throughout, synchronized with <Audio 1>.

non_diegetic_music: N/A
"""

BAD_PROSE = "Extreme close-up, static, blue-haired woman; 50mm close-up, static; matching <Picture 2> EXACTLY TWO PEOPLE, no third person. Lip sync to the audio: 一步一步地爬到最高！"

def _wf(text):
    return {"100": {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": {"prompt": text}}}

class TestH3PromptStructure(unittest.TestCase):
    def test_good_six_sections(self):
        r = C.check_h3_prompt_structure(_wf(GOOD))
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["mode"], "ref2va")
        self.assertEqual(r["checked_nodes"], 1)

    def test_prose_rejected(self):
        r = C.check_h3_prompt_structure(_wf(BAD_PROSE))
        self.assertFalse(r["ok"])
        self.assertGreaterEqual(len(r["errors"]), 5)
        joined = "\n".join(r["errors"] + r["hints"])
        self.assertIn("subject_definitions", joined)
        self.assertIn("[Shot N]", joined)
        self.assertIn("Lip sync to the audio", joined)

    def test_missing_summary_prefix(self):
        bad = GOOD.replace("[reference generation + audio reuse] ", "")
        r = C.check_h3_prompt_structure(_wf(bad))
        self.assertFalse(r["ok"])
        self.assertTrue(any("summary" in e and "任务类型前缀" in e for e in r["errors"]))

    def test_bad_retention_marker(self):
        bad = GOOD.replace("fully_preserved - blue hair", "preserved - blue hair")
        r = C.check_h3_prompt_structure(_wf(bad))
        self.assertFalse(r["ok"])
        self.assertTrue(any("固定英文标记" in e for e in r["errors"]))

    def test_undefined_label(self):
        bad = GOOD.replace("<Subject 1> (S1) says", "<Subject 9> (S1) says")
        r = C.check_h3_prompt_structure(_wf(bad))
        self.assertFalse(r["ok"])
        self.assertTrue(any("未定义标签" in e for e in r["errors"]))

    def test_shot_timestamp(self):
        bad = GOOD.replace("[Shot 2] At 00:03.200,", "[Shot 2]")
        r = C.check_h3_prompt_structure(_wf(bad))
        self.assertFalse(r["ok"])
        self.assertTrue(any("切点时间戳" in e for e in r["errors"]))

    def test_live_1812(self):
        with open(os.path.expanduser('~/.cf-token'), encoding='utf-8') as fh:
            tok = fh.read().strip()
        try:
            req = urllib.request.Request('http://192.168.188.11:8787/api/queue-tasks/by-no/1812?include_prompt=1',
                                         headers={'X-CF-Token': tok})
            d = json.load(urllib.request.urlopen(req, timeout=15))
        except Exception as e:
            self.skipTest('serv 不可达: ' + str(e))
        r = C.check_h3_prompt_structure(d['prompt'])
        self.assertTrue(r['ok'], r['errors'])
        self.assertEqual(r['mode'], 'ref2va')

if __name__ == '__main__':
    unittest.main(verbosity=2)
