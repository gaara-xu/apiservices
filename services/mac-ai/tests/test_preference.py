"""隔离模型目录验证分类器、幂等样本和失败时旧模型保留。"""
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock
from mac_ai.preference import Preference
from mac_ai.settings import SERVICE_DIR


class PreferenceTests(unittest.TestCase):
    def test_training_and_pinned_model(self):
        """验证两类样本和小图降权边界，停止的候选训练不改变正式模型。"""
        with tempfile.TemporaryDirectory(dir=SERVICE_DIR/'runtime') as temporary:
            engine = Mock()
            preference = Preference(engine, temporary, 'http://test')
            preference.embedding = Mock(side_effect=lambda content: [1.,0.] if content.startswith(b'like') else [0.,1.])
            run = str(uuid.uuid4())
            self.assertFalse(preference.status()['trained'])
            job = str(uuid.uuid4())
            preference.sample(run,job,'like',b'like')
            preference.sample(run,job,'like',b'like')
            self.assertEqual(preference.embedding.call_count,1)
            with self.assertRaises(ValueError): preference.finalize(run,2)
            with self.assertRaises(ValueError): preference.sample(run,job,'notlike',b'bad')
            preference.sample(run,str(uuid.uuid4()),'notlike',b'notlike')
            model = preference.finalize(run,2)
            self.assertEqual(model['samples'],2)
            # 固定模拟特征，验证 500 KB 以下两档进一步降权及各档边界，训练结果保持一致。
            original = preference.predict(run, b'like'.ljust(800 * 1024))
            self.assertEqual(original['label'], 'like')
            for size, weight in [(300*1024-1, 0.10), (300*1024, 0.30), (500*1024-1, 0.30),
                                 (500*1024, 0.8), (800*1024-1, 0.8), (800*1024, 1.0)]:
                result = preference.predict(run, b'like'.ljust(size))
                expected = original['score'] * weight
                self.assertAlmostEqual(result['score'], expected)
                self.assertEqual(result['label'], 'like' if expected >= 0.5 else 'notlike')
            self.assertEqual(preference.predict(run,b'notlike')['label'],'notlike')
            self.assertEqual(preference.finalize(run,2),model)
            stopped = str(uuid.uuid4())
            preference.sample(stopped,str(uuid.uuid4()),'like',b'like')
            with self.assertRaises(ValueError): preference.finalize(stopped,1)
            self.assertEqual(preference.status()['model_version'],run)
            with self.assertRaises(ValueError): preference.identifier('../outside')

    def test_reuse_latest_label_and_success_manifest(self):
        """缓存不重复编码，改标签使用最新值，未确认候选不影响有效样本训练。"""
        with tempfile.TemporaryDirectory(dir=SERVICE_DIR/'runtime') as temporary:
            preference=Preference(Mock(),temporary,'http://test')
            preference.embedding=Mock(return_value=[1.0]+[0.0]*1151)
            source_run,source_job,run,job=[str(uuid.uuid4()) for _ in range(4)]
            original=preference.sample(source_run,source_job,'like',b'picture')
            result=preference.reuse(run,job,'notlike',source_run,source_job,original['content_sha256'])
            self.assertEqual(result['label'],'notlike')
            self.assertTrue(result['reused'])
            self.assertEqual(preference.embedding.call_count,1)
            positive=str(uuid.uuid4())
            preference.sample(run,positive,'like',b'positive')
            preference.sample(run,str(uuid.uuid4()),'like',b'unconfirmed')
            metadata=preference.finalize(run,2,[job,positive])
            self.assertEqual((metadata['samples'],metadata['positive'],metadata['negative']),(2,1,1))
            with self.assertRaises(ValueError):
                preference.reuse(run,str(uuid.uuid4()),'like',source_run,source_job,'wrong_digest')


if __name__ == '__main__': unittest.main()
