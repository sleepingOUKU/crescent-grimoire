"""存储并发测试 — 覆盖多协程并发追加 JSONL、并发读写状态文件、配置文件并发写入。

设计文档: 项目审查问题改进方案 §8.4
"""

import asyncio
import json
import os
import tempfile

import pytest


@pytest.fixture
def tmp_dir():
    with tempfile.TemporaryDirectory() as d:
        yield d


class TestFileAppendStoreConcurrency:
    """FileAppendStore 并发追加测试。"""

    @pytest.mark.asyncio
    async def test_concurrent_appends(self, tmp_dir):
        """多协程并发追加 JSONL，验证数据完整性。"""
        from crescent.storage.file_stores import FileAppendStore

        store = FileAppendStore(tmp_dir)
        
        async def append_item(i):
            await store.append("test.jsonl", {"index": i, "data": f"item_{i}"})
        
        await asyncio.gather(*[append_item(i) for i in range(50)])
        
        all_items = await store.read_all("test.jsonl")
        assert len(all_items) == 50
        
        indices = {item["index"] for item in all_items}
        assert indices == set(range(50))

    @pytest.mark.asyncio
    async def test_concurrent_append_and_read(self, tmp_dir):
        """并发追加和读取不冲突。"""
        from crescent.storage.file_stores import FileAppendStore

        store = FileAppendStore(tmp_dir)
        
        for i in range(10):
            await store.append("test_rw.jsonl", {"index": i})
        
        async def read_last():
            return await store.read_last("test_rw.jsonl", 5)
        
        async def append_more(i):
            await store.append("test_rw.jsonl", {"index": i})
        
        results = await asyncio.gather(
            *[read_last() for _ in range(10)],
            *[append_more(i) for i in range(10, 20)],
        )
        
        for r in results[:10]:
            assert isinstance(r, list)
            assert len(r) <= 5

    @pytest.mark.asyncio
    async def test_read_last_performance(self, tmp_dir):
        """read_last 大文件性能测试（验证从末尾读取）。"""
        from crescent.storage.file_stores import FileAppendStore

        store = FileAppendStore(tmp_dir)
        
        for i in range(1000):
            await store.append("perf.jsonl", {"index": i, "data": "x" * 100})
        
        last_10 = await store.read_last("perf.jsonl", 10)
        assert len(last_10) == 10
        assert last_10[-1]["index"] == 999


class TestConfigManagerConcurrency:
    """ConfigManager 并发写入测试。"""

    @pytest.mark.asyncio
    async def test_concurrent_save_load(self, tmp_dir):
        """并发保存和加载配置不损坏数据。"""
        from crescent.core.config_manager import ConfigManager

        config_path = os.path.join(tmp_dir, "config.json")
        initial_config = {"llm": {"model": "test"}, "web": {"port": 8127}}
        with open(config_path, "w") as f:
            json.dump(initial_config, f)

        cm = ConfigManager(config_path)
        cm.load()

        async def update_and_save(key, value):
            cm.set(key, value)
            cm.save()

        await asyncio.gather(
            update_and_save("web.port", 9000),
            update_and_save("web.host", "0.0.0.0"),
            update_and_save("llm.model", "new-model"),
        )

        cm2 = ConfigManager(config_path)
        cm2.load()
        assert cm2.get("web.port") == 9000
        assert cm2.get("web.host") == "0.0.0.0"
        assert cm2.get("llm.model") == "new-model"


class TestFileStateStoreConcurrency:
    """FileStateStore 并发读写测试。"""

    @pytest.mark.asyncio
    async def test_concurrent_write_same_key(self, tmp_dir):
        """并发写入同一 key 不损坏数据。"""
        from crescent.storage.file_stores import FileStateStore

        store = FileStateStore(tmp_dir)

        async def write_data(i):
            await store.write("shared.json", {"counter": i, "writer": i})

        await asyncio.gather(*[write_data(i) for i in range(20)])

        data = await store.read("shared.json")
        assert data is not None
        assert "counter" in data
        assert "writer" in data

    @pytest.mark.asyncio
    async def test_concurrent_write_different_keys(self, tmp_dir):
        """并发写入不同 key 互不干扰。"""
        from crescent.storage.file_stores import FileStateStore

        store = FileStateStore(tmp_dir)

        async def write_key(i):
            await store.write(f"key_{i}.json", {"value": i})

        await asyncio.gather(*[write_key(i) for i in range(20)])

        for i in range(20):
            data = await store.read(f"key_{i}.json")
            assert data is not None
            assert data["value"] == i
