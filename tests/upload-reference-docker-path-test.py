"""upload_reference 支持把 dsh-docker 容器内的 /home/fireabyss/... 映射到宿主挂载目录。"""
import os, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'mcp'))

class TestUploadReferenceDockerPath(unittest.TestCase):
    def test_mapping_present(self):
        src = open(os.path.join(ROOT, 'mcp', 'task_core.py'), encoding='utf-8').read()
        self.assertIn('/var/docker-files/dsh-docker/fireabyss', src)
        self.assertIn("src.startswith('/home/fireabyss/')", src)
        self.assertIn('自动映射到宿主挂载目录', src)

    def test_real_container_file_maps(self):
        src = '/home/fireabyss/11-Moives/canvas/session-08108510-3698-4c12-baec-f8866bc1cae1/7147602a-abb1-49eb-9259-f97077b5c7ae_00001_.png'
        mapped = os.path.join('/var/docker-files/dsh-docker/fireabyss', src[len('/home/fireabyss/'):])
        self.assertTrue(os.path.isfile(mapped), mapped)
        self.assertFalse(os.path.isfile(src))

if __name__ == '__main__':
    unittest.main(verbosity=2)
