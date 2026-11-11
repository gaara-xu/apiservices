"""验证直接删除不依赖模型或学习状态且保留已有记录。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock,patch
from app.image_preference import cleanup

class CleanupTests(unittest.TestCase):
    def test_direct_delete(self):
        """喜欢及不喜欢原图均直接删除，移出目标分类的图片不误删。"""
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2]/'runtime') as directory:
            root=Path(directory);path=root/'test.jpg'
            for folder in ('all','good','like','notlike','ai_like','ai_notlike'):
                path.write_bytes(b'fixture');row={'id':'test','folder':folder,'root_path':str(root),'relative_path':'test.jpg'}
                conn=MagicMock();cur=conn.cursor.return_value.__enter__.return_value;cur.fetchone.return_value=row
                with patch.object(cleanup.service,'locked_connection') as locked,patch.object(cleanup,'audit'),patch.object(cleanup,'connect') as unused:
                    locked.return_value.__enter__.return_value=conn
                    payload={'image_id':'test','folder':folder,'root':str(root)}
                    self.assertEqual(cleanup.delete_image(payload)['status'],'deleted');self.assertFalse(path.exists());unused.assert_not_called()
                    path.write_bytes(b'fixture');row['folder']='moved_elsewhere'
                    self.assertEqual(cleanup.delete_image(payload)['status'],'skipped');self.assertTrue(path.exists())
