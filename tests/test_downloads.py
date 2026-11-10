"""隔离验证打包快照与确认删除，绝不读取真实图片。"""
import hashlib
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock,MagicMock,patch
from app.image_preference import downloads

class DownloadTests(unittest.TestCase):
    def test_pack_and_confirm(self):
        """打包内容哈希准确；仅下载不删图，删除模式只提交快照且任务ID可去重。"""
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2]/'runtime') as directory:
            root=Path(directory);(root/'a.jpg').write_bytes(b'fixture')
            archive=root/'download.zip';identifier='11111111-1111-4111-8111-111111111111'
            cur=Mock();cur.fetchall.return_value=[{'id':'sample','relative_path':'a.jpg'}]
            conn=MagicMock();conn.cursor.return_value.__enter__.return_value=cur
            with patch.object(downloads,'connect') as connect,patch.object(downloads.service,'scan'),patch.object(downloads.service,'folder_config',return_value={'like':root}),patch.object(downloads,'archive_path',return_value=archive),patch.object(downloads,'submit') as submit:
                connect.return_value.__enter__.return_value=conn
                result=downloads.pack_images({'id':identifier})
                with zipfile.ZipFile(archive) as file:self.assertEqual(file.read('a.jpg'),b'fixture')
                self.assertEqual(result['manifest'][0]['expected_sha256'],hashlib.sha256(b'fixture').hexdigest())
                row={'state':'completed','payload':{'delete_after':False},'result':result}
                with patch.object(downloads,'get_job',return_value=row):
                    downloads.confirm_download(identifier);submit.assert_not_called()
                    row['payload']['delete_after']=True
                    downloads.confirm_download(identifier);downloads.confirm_download(identifier)
                    self.assertEqual(submit.call_args_list[0],submit.call_args_list[1])
                self.assertTrue((root/'a.jpg').exists())
