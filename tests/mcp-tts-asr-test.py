"""job MCP 暴露 submit_tts / submit_asr 高层工具。"""
import os, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'mcp'))
import task_core

class TestTtsAsrTools(unittest.TestCase):
    def test_tools_registered(self):
        names = {t['name'] for t in task_core.TOOLS}
        self.assertIn('submit_tts', names)
        self.assertIn('submit_asr', names)
    def test_tts_schema(self):
        t = next(t for t in task_core.TOOLS if t['name'] == 'submit_tts')
        self.assertIn('text', t['inputSchema']['required'])
        self.assertIn('voice', t['inputSchema']['properties'])
    def test_asr_schema(self):
        t = next(t for t in task_core.TOOLS if t['name'] == 'submit_asr')
        self.assertIn('audio', t['inputSchema']['properties'])
        self.assertIn('audio_path', t['inputSchema']['properties'])
    def test_dispatch_builds_workflow(self):
        src = open(task_core.__file__, encoding='utf-8').read()
        self.assertIn('"SpeechKokoroTTS"', src)
        self.assertIn('"SpeechSenseVoiceASR"', src)
        self.assertIn('"task_kind": "tts"', src)
        self.assertIn('"task_kind": "asr"', src)

if __name__ == '__main__':
    unittest.main(verbosity=2)
