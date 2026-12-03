"""v1.8.0 生产内存保护回归：跨进程闸门 / 模型用完即卸 / 超时降级。"""
import threading
import unittest
from unittest import mock

from tests.v180 import support  # noqa: F401  初始化隔离测试库与数据目录

from app.config import settings
from app.services import embeddings, resource_gate


class FakeModel:
    def embed(self, texts):
        return [[0.1, 0.2, 0.3] for _ in texts]


class ResourceGateTest(unittest.TestCase):
    def test_second_thread_cannot_enter_while_held(self):
        seen = []

        def contender():
            try:
                with resource_gate.heavy_gate(0.2, "test-contender"):
                    seen.append("acquired")
            except TimeoutError:
                seen.append("timeout")

        with resource_gate.heavy_gate(1.0, "test-holder"):
            t = threading.Thread(target=contender)
            t.start()
            t.join(5)
        self.assertEqual(seen, ["timeout"])

    def test_gate_released_after_exception(self):
        with self.assertRaises(RuntimeError):
            with resource_gate.heavy_gate(1.0, "test-error"):
                raise RuntimeError("boom")
        # 能再次获取说明锁已经释放
        with resource_gate.heavy_gate(1.0, "test-again"):
            pass


class EmbeddingMemoryGuardTest(unittest.TestCase):
    def setUp(self):
        self._old = {
            "provider": settings.ai_embedding_provider,
            "min_free": settings.ai_embedding_min_free_mb,
            "estimated": settings.ai_embedding_estimated_mb,
            "safety": settings.ai_embedding_safety_mb,
            "unload": settings.ai_embedding_unload_after_use,
            "wait": settings.ai_embedding_lock_wait_seconds,
        }
        settings.ai_embedding_provider = "fastembed"
        settings.ai_embedding_min_free_mb = 350
        settings.ai_embedding_estimated_mb = 260
        settings.ai_embedding_safety_mb = 120
        settings.ai_embedding_unload_after_use = True
        settings.ai_embedding_lock_wait_seconds = 3.0
        embeddings._model = None
        embeddings._loaded_once = False

    def tearDown(self):
        settings.ai_embedding_provider = self._old["provider"]
        settings.ai_embedding_min_free_mb = self._old["min_free"]
        settings.ai_embedding_estimated_mb = self._old["estimated"]
        settings.ai_embedding_safety_mb = self._old["safety"]
        settings.ai_embedding_unload_after_use = self._old["unload"]
        settings.ai_embedding_lock_wait_seconds = self._old["wait"]
        embeddings._model = None
        embeddings._loaded_once = False

    def test_required_free_uses_estimate_plus_safety(self):
        embeddings._loaded_once = False
        self.assertEqual(embeddings._required_free_mb(), 380)

    def test_warm_reload_uses_estimate_without_extra_margin(self):
        """同一进程热重载：分配器已持有模型堆，不再重复加安全余量。"""
        embeddings._loaded_once = True
        try:
            self.assertEqual(embeddings._required_free_mb(), 260)
        finally:
            embeddings._loaded_once = False

    def test_cgroup_limit_is_used_for_container_available_memory(self):
        values = {
            "/sys/fs/cgroup/memory.max": 512 * 1024 * 1024,
            "/sys/fs/cgroup/memory.current": 100 * 1024 * 1024,
        }

        def fake_read(path):
            return values.get(path)

        with mock.patch.object(embeddings, "_read_int", side_effect=fake_read), \
             mock.patch.object(embeddings, "_cgroup_reclaimable_mb", return_value=0):
            self.assertEqual(embeddings._cgroup_available_mb(), 412)

    def test_cgroup_reclaimable_cache_not_counted_as_used(self):
        """页缓存可回收，不能把它当成真实占用而拒绝加载模型。"""
        values = {
            "/sys/fs/cgroup/memory.max": 512 * 1024 * 1024,
            "/sys/fs/cgroup/memory.current": 200 * 1024 * 1024,
        }

        def fake_read(path):
            return values.get(path)

        with mock.patch.object(embeddings, "_read_int", side_effect=fake_read), \
             mock.patch.object(
                 embeddings, "_cgroup_reclaimable_mb", return_value=100
             ):
            self.assertEqual(embeddings._cgroup_available_mb(), 412)

    def test_model_is_unloaded_after_embedding(self):
        def fake_load():
            embeddings._model = FakeModel()
            return embeddings._model

        with mock.patch.object(embeddings, "is_available", return_value=True), mock.patch.object(
            embeddings, "_load_model", side_effect=fake_load
        ):
            out = embeddings.embed_texts(["你好", "世界"])
        self.assertEqual(len(out), 2)
        self.assertIsNone(embeddings._model)

    def test_embed_texts_splits_large_input_into_batches(self):
        """长文档分块很多时必须小批编码，避免单批张量峰值 OOM。"""
        sizes = []

        class BatchModel:
            def embed(self, texts):
                sizes.append(len(texts))
                return [[0.1, 0.2] for _ in texts]

        old = settings.ai_embedding_batch_size
        settings.ai_embedding_batch_size = 2
        try:
            with mock.patch.object(embeddings, "is_available", return_value=True), \
                 mock.patch.object(embeddings, "_load_model", return_value=BatchModel()):
                out = embeddings.embed_texts(["a", "b", "c", "d", "e"])
            self.assertEqual(len(out), 5)
            self.assertEqual(sizes, [2, 2, 1])
        finally:
            settings.ai_embedding_batch_size = old

    def test_busy_gate_degrades_instead_of_hanging(self):
        settings.ai_embedding_lock_wait_seconds = 0.1
        with resource_gate.heavy_gate(1.0, "test-ocr-holder"):
            with mock.patch.object(embeddings, "is_available", return_value=True):
                with self.assertRaises(embeddings.EmbeddingUnavailable):
                    embeddings.embed_texts(["无法拿到闸门"])


class EmbeddingIntegrityTest(unittest.TestCase):
    """加载模型时用探测文本校验维度，防止模型文件损坏 / 版本错误静默入索引。"""

    def setUp(self):
        import types
        import sys

        self._old = {
            "provider": settings.ai_embedding_provider,
            "expected": settings.ai_embedding_expected_dim,
        }
        settings.ai_embedding_provider = "fastembed"
        settings.ai_embedding_expected_dim = 512
        embeddings._model = None
        embeddings._loaded_once = False
        embeddings._last_error = None
        embeddings._last_error_at = 0.0
        self._sys = sys
        self._types = types

    def tearDown(self):
        settings.ai_embedding_provider = self._old["provider"]
        settings.ai_embedding_expected_dim = self._old["expected"]
        embeddings._model = None
        embeddings._loaded_once = False
        embeddings._last_error = None
        embeddings._last_error_at = 0.0

    def _fake_module(self, dim):
        fake = self._types.ModuleType("fastembed")

        class FakeTextEmbedding:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def embed(self, texts):
                return iter([[0.0] * dim for _ in texts])

        fake.TextEmbedding = FakeTextEmbedding
        return fake

    def test_wrong_dimension_rejected(self):
        with mock.patch.dict(self._sys.modules, {"fastembed": self._fake_module(3)}), \
             mock.patch.object(embeddings, "_available_memory_mb", return_value=9999):
            with self.assertRaises(embeddings.EmbeddingUnavailable):
                embeddings._load_model()
        self.assertIsNone(embeddings._model)
        self.assertIn("维度", embeddings._last_error or "")

    def test_expected_dimension_accepted(self):
        with mock.patch.dict(self._sys.modules, {"fastembed": self._fake_module(512)}), \
             mock.patch.object(embeddings, "_available_memory_mb", return_value=9999):
            model = embeddings._load_model()
        self.assertIsNotNone(model)
        self.assertIsNone(embeddings._last_error)


if __name__ == "__main__":
    unittest.main()
