"""Tests for search module — provider 注册表 + meta 驱动的多源搜索引擎。

覆盖：
- 各 provider 独立单测（mock httpx 验证请求体与响应解析）
- meta 字段校验 / 注册表完整性
- 引擎链构建顺序、屏蔽性（engine 不 import providers 包内具体类）
- 旧配置格式兼容、降级、熔断冷却与半开恢复
- ConfigManager 旧 search 配置迁移
"""

import inspect
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from crescent.capability.tool.builtins.search import (
    SEARCH_PROVIDER_REGISTRY,
    ConfigField,
    SearchEngine,
    SearchProvider,
    SearchResponse,
    SearchResult,
)
from crescent.capability.tool.builtins.search import engine as engine_module
from crescent.capability.tool.builtins.search.providers.baidu import BaiduProvider
from crescent.capability.tool.builtins.search.providers.bing_cn import BingCNProvider
from crescent.capability.tool.builtins.search.providers.bocha import BochaProvider
from crescent.capability.tool.builtins.search.providers.doubao import DoubaoProvider
from crescent.capability.tool.builtins.search.providers.tavily import TavilyProvider

_TAVILY_MODULE = "crescent.capability.tool.builtins.search.providers.tavily"
_DOUBAO_MODULE = "crescent.capability.tool.builtins.search.providers.doubao"
_BOCHA_MODULE = "crescent.capability.tool.builtins.search.providers.bocha"


# ── 工具函数 ────────────────────────────────────────────────────


def _http_response(data: dict | None = None, status: int = 200, text: str | None = None) -> httpx.Response:
    """构造带 request 的 httpx.Response（text 与 json 互斥，否则 text 会覆盖 body）。"""
    if text is not None:
        return httpx.Response(status, text=text, request=httpx.Request("GET", "https://test.local"))
    return httpx.Response(status, json=data, request=httpx.Request("GET", "https://test.local"))


def _patch_httpx(module_path: str, response: httpx.Response):
    """patch 指定 provider 模块的 httpx.AsyncClient，返回 (patcher, mock client)。"""
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=response)
    client.get = AsyncMock(return_value=response)
    patcher = patch(f"{module_path}.httpx.AsyncClient", return_value=client)
    return patcher, client


def _ok_response(backend: str) -> SearchResponse:
    return SearchResponse(
        query="q",
        results=[SearchResult(title="R1", url="https://a.com", source=backend)],
        total_count=1,
        backend=backend,
    )


@pytest.fixture(autouse=True)
def _clean_circuit():
    """每个测试前后清空模块级熔断状态。"""
    engine_module.reset_circuit_state()
    yield
    engine_module.reset_circuit_state()


# ── Search Models ──────────────────────────────────────────────


class TestSearchModels:
    def test_search_result(self):
        result = SearchResult(title="Test", url="https://example.com", snippet="A test", source="bing_cn")
        assert result.title == "Test"
        assert result.url == "https://example.com"
        assert result.snippet == "A test"
        assert result.source == "bing_cn"

    def test_search_response(self):
        results = [SearchResult(title="R1", url="https://a.com")]
        response = SearchResponse(query="test", results=results, total_count=1, backend="bing_cn")
        assert response.query == "test"
        assert len(response.results) == 1
        assert response.backend == "bing_cn"


# ── Meta 与注册表 ──────────────────────────────────────────────


class TestMetaAndRegistry:
    def test_registry_integrity(self):
        assert set(SEARCH_PROVIDER_REGISTRY) == {"bing_cn", "baidu", "bocha", "tavily", "doubao"}
        for name, cls in SEARCH_PROVIDER_REGISTRY.items():
            assert issubclass(cls, SearchProvider)
            assert cls.meta.name == name
            assert cls.meta.display_name

    def test_builtin_flags(self):
        # 内置兜底：无配置字段，默认启用
        for name in ("bing_cn", "baidu"):
            meta = SEARCH_PROVIDER_REGISTRY[name].meta
            assert meta.builtin is True
            assert meta.config_fields == []
        # API 类：必填敏感 api_key
        for name in ("bocha", "tavily", "doubao"):
            meta = SEARCH_PROVIDER_REGISTRY[name].meta
            assert meta.builtin is False
            api_key = next(f for f in meta.config_fields if f.key == "api_key")
            assert api_key.required is True
            assert api_key.sensitive is True
            assert api_key.type == "password"

    def test_doubao_meta_fields(self):
        meta = DoubaoProvider.meta
        keys = [f.key for f in meta.config_fields]
        assert keys == ["api_key", "endpoint", "search_type"]
        endpoint = meta.config_fields[1]
        assert endpoint.default == "https://open.feedcoopapi.com/search_api/web_search"
        search_type = meta.config_fields[2]
        assert search_type.type == "select"
        assert search_type.options == ["web"]

    def test_meta_to_dict(self):
        data = TavilyProvider.meta.to_dict()
        assert data["name"] == "tavily"
        assert data["builtin"] is False
        assert isinstance(data["config_fields"], list)
        field = data["config_fields"][0]
        assert field["key"] == "api_key"
        assert field["type"] == "password"
        # default 为 None 时不应出现在序列化结果中
        assert "default" not in field

    def test_config_field_to_dict_select_options(self):
        f = ConfigField(key="k", label="K", type="select", default="web", options=["web"])
        data = f.to_dict()
        assert data["default"] == "web"
        assert data["options"] == ["web"]

    def test_is_configured(self):
        assert TavilyProvider({}).is_configured() is False
        assert TavilyProvider({"api_key": ""}).is_configured() is False
        assert TavilyProvider({"api_key": "tvly-1"}).is_configured() is True
        # 内置无必填字段，永远配置完整
        assert BingCNProvider({}).is_configured() is True
        assert BaiduProvider().is_configured() is True

    def test_get_timeout(self):
        assert TavilyProvider({"timeout": 20}).get_timeout() == 20.0
        assert TavilyProvider({}).get_timeout() == 10.0
        assert TavilyProvider({"timeout": "bad"}).get_timeout() == 10.0


# ── Tavily Provider ────────────────────────────────────────────


class TestTavilyProvider:
    async def test_request_and_parse(self):
        data = {
            "results": [
                {"title": "T1", "url": "https://a.com", "content": "C1"},
                {"title": "", "url": "https://b.com", "content": "无标题应被跳过"},
            ]
        }
        patcher, client = _patch_httpx(_TAVILY_MODULE, _http_response(data))
        with patcher:
            provider = TavilyProvider({"api_key": "tvly-123"})
            resp = await provider.search("python", max_results=5)

        call = client.post.call_args
        assert call.args[0] == "https://api.tavily.com/search"
        assert call.kwargs["headers"]["Authorization"] == "Bearer tvly-123"
        assert call.kwargs["json"] == {"query": "python", "max_results": 5, "search_depth": "basic"}
        assert resp.backend == "tavily"
        assert len(resp.results) == 1
        assert resp.results[0].title == "T1"
        assert resp.results[0].snippet == "C1"
        assert resp.results[0].source == "tavily"

    async def test_http_error_raises(self):
        patcher, _ = _patch_httpx(_TAVILY_MODULE, _http_response(status=401))
        with patcher:
            provider = TavilyProvider({"api_key": "bad"})
            with pytest.raises(RuntimeError, match="HTTP 401"):
                await provider.search("x")


# ── 豆包搜索 Provider ─────────────────────────────────────────


class TestDoubaoProvider:
    async def test_request_default_endpoint_and_parse(self):
        # 官方 Custom 版结构：请求大驼峰字段，响应 Result.WebResults[]
        data = {
            "ResponseMetadata": {},
            "Result": {
                "WebResults": [
                    {"Title": "T1", "Url": "https://a.com", "Snippet": "摘要1", "Summary": "长摘要1"},
                    {"Title": "T2", "Url": "https://b.com", "Snippet": [{"Text": "段一"}, {"Text": "段二"}]},
                ]
            },
        }
        patcher, client = _patch_httpx(_DOUBAO_MODULE, _http_response(data))
        with patcher:
            provider = DoubaoProvider({"api_key": "dk-1"})
            resp = await provider.search("天气", max_results=5)

        call = client.post.call_args
        assert call.args[0] == "https://open.feedcoopapi.com/search_api/web_search"
        assert call.kwargs["headers"]["Authorization"] == "Bearer dk-1"
        assert call.kwargs["json"] == {"Query": "天气", "SearchType": "web", "Count": 5}
        assert resp.backend == "doubao"
        assert len(resp.results) == 2
        assert resp.results[0].source == "doubao"
        # Summary 优先于 Snippet
        assert resp.results[0].snippet == "长摘要1"
        assert resp.results[1].snippet == "段一 段二"

    async def test_custom_endpoint_and_lowercase_keys(self):
        data = {
            "Result": {
                "search_result": [
                    {"title": "T1", "url": "https://a.com", "summary": ["纯文本摘要"]},
                ]
            }
        }
        patcher, client = _patch_httpx(_DOUBAO_MODULE, _http_response(data))
        with patcher:
            provider = DoubaoProvider({
                "api_key": "dk-1",
                "endpoint": "https://open.feedcoopapi.com/search_api/global_search",
            })
            resp = await provider.search("q")

        assert client.post.call_args.args[0].endswith("/global_search")
        assert len(resp.results) == 1
        assert resp.results[0].snippet == "纯文本摘要"

    async def test_response_metadata_error_raises(self):
        data = {"ResponseMetadata": {"Error": {"Code": "InvalidApi", "Message": "bad key"}}}
        patcher, _ = _patch_httpx(_DOUBAO_MODULE, _http_response(data))
        with patcher:
            provider = DoubaoProvider({"api_key": "dk-1"})
            with pytest.raises(RuntimeError, match="InvalidApi"):
                await provider.search("q")

    async def test_result_error_code_raises(self):
        data = {"Result": {"ErrorCode": 10001, "ErrorMsg": "quota exceeded"}}
        patcher, _ = _patch_httpx(_DOUBAO_MODULE, _http_response(data))
        with patcher:
            provider = DoubaoProvider({"api_key": "dk-1"})
            with pytest.raises(RuntimeError, match="10001"):
                await provider.search("q")


# ── Bocha Provider ─────────────────────────────────────────────


class TestBochaProvider:
    async def test_request_and_parse(self):
        data = {
            "data": {
                "webPages": {
                    "value": [
                        {"name": "Title 1", "url": "https://a.com", "snippet": "Snippet 1"},
                        {"name": "Title 2", "url": "https://b.com", "snippet": "Snippet 2"},
                    ]
                }
            }
        }
        patcher, client = _patch_httpx(_BOCHA_MODULE, _http_response(data))
        with patcher:
            provider = BochaProvider({"api_key": "sk-bocha"})
            resp = await provider.search("新闻", max_results=5)

        call = client.post.call_args
        assert call.args[0] == "https://api.bochaai.com/v1/web-search"
        assert call.kwargs["headers"]["Authorization"] == "Bearer sk-bocha"
        assert call.kwargs["json"] == {
            "query": "新闻", "count": 5, "summary": True, "freshness": "noLimit",
        }
        assert len(resp.results) == 2
        assert resp.results[0].source == "bocha"
        assert resp.backend == "bocha"


# ── Bing CN Provider ───────────────────────────────────────────


class TestBingCNProvider:
    def test_parse_results_empty(self):
        assert BingCNProvider._parse_results("<html></html>", 5) == []

    def test_parse_results_with_data(self):
        html_content = '''
        <html>
        <li class="b_algo">
            <h2><a href="https://example.com/1">Title 1</a></h2>
            <p class="b_lineclamp2">Snippet 1</p>
        </li>
        <li class="b_algo">
            <h2><a href="https://example.com/2">Title 2</a></h2>
            <div class="b_caption"><p>Snippet 2</p></div>
        </li>
        </html>
        '''
        results = BingCNProvider._parse_results(html_content, 5)
        assert len(results) == 2
        assert results[0].title == "Title 1"
        assert results[0].url == "https://example.com/1"
        assert results[0].snippet == "Snippet 1"
        assert results[0].source == "bing_cn"
        assert results[1].title == "Title 2"
        assert results[1].snippet == "Snippet 2"

    def test_parse_results_html_entities(self):
        html_content = '''
        <html>
        <li class="b_algo">
            <h2><a href="https://example.com/">Test &amp; Title</a></h2>
            <p class="b_lineclamp2">Test &quot;snippet&quot;</p>
        </li>
        </html>
        '''
        results = BingCNProvider._parse_results(html_content, 5)
        assert len(results) == 1
        assert results[0].title == "Test & Title"
        assert results[0].snippet == 'Test "snippet"'


# ── Baidu Provider ─────────────────────────────────────────────


class TestBaiduProvider:
    def test_parse_results_empty(self):
        assert BaiduProvider._parse_results("<html></html>", 5) == []

    def test_parse_results_with_data(self):
        html_content = '''
        <html>
        <div class="result c-container">
            <h3 class="t"><a href="https://example.com/1">Title 1</a></h3>
            <div class="c-abstract">Abstract 1</div>
        </div>
        <div class="c-container">
            <h3><a href="https://example.com/2">Title 2</a></h3>
            <span class="content-right_abc">Abstract 2</span>
        </div>
        </html>
        '''
        results = BaiduProvider._parse_results(html_content, 5)
        assert len(results) == 2
        assert results[0].title == "Title 1"
        assert results[0].source == "baidu"
        assert results[0].snippet == "Abstract 1"


# ── Search Engine ──────────────────────────────────────────────


class TestSearchEngine:
    def test_default_chain(self):
        engine = SearchEngine()
        assert engine.available_backends == ["bing_cn", "baidu"]

    def test_chain_order_and_skip_rules(self):
        config = {
            "chain": ["tavily", "unknown_x", "doubao", "bing_cn", "baidu"],
            "providers": {
                "tavily": {"enabled": True, "api_key": "tvly-1"},
                # doubao 启用但缺 api_key → 配置不完整被跳过
                "doubao": {"enabled": True, "api_key": ""},
            },
        }
        engine = SearchEngine(config)
        assert engine.available_backends == ["tavily", "bing_cn", "baidu"]

    def test_disabled_provider_skipped(self):
        config = {
            "chain": ["tavily", "bing_cn"],
            "providers": {"tavily": {"enabled": False, "api_key": "tvly-1"}},
        }
        engine = SearchEngine(config)
        assert engine.available_backends == ["bing_cn"]

    def test_api_provider_requires_explicit_enable(self):
        # 未声明 enabled 的 API 类 provider 不应默认参与链
        config = {"chain": ["tavily", "bing_cn"], "providers": {"tavily": {"api_key": "tvly-1"}}}
        engine = SearchEngine(config)
        assert engine.available_backends == ["bing_cn"]

    def test_timeout_injection(self):
        config = {
            "chain": ["tavily", "bing_cn"],
            "timeout": 30,
            "providers": {"tavily": {"enabled": True, "api_key": "tvly-1"}},
        }
        engine = SearchEngine(config)
        assert engine._candidates[0].get_timeout() == 30.0

    async def test_search_fallback(self):
        """首个 provider 失败时降级到下一个。"""
        config = {"chain": ["bing_cn", "baidu"]}
        with patch.object(BingCNProvider, "search", AsyncMock(side_effect=RuntimeError("fail"))):
            with patch.object(BaiduProvider, "search", AsyncMock(return_value=_ok_response("baidu"))):
                result = await SearchEngine(config).search("test")
                assert result.backend == "baidu"
                assert len(result.results) == 1

    async def test_empty_result_falls_back_without_circuit_penalty(self):
        """空结果降级到下一个，但不计入熔断失败。"""
        config = {"chain": ["bing_cn", "baidu"], "circuit": {"failure_threshold": 1}}
        empty = SearchResponse(query="q", results=[], backend="bing_cn")
        with patch.object(BingCNProvider, "search", AsyncMock(return_value=empty)):
            with patch.object(BaiduProvider, "search", AsyncMock(return_value=_ok_response("baidu"))):
                result = await SearchEngine(config).search("q")
                assert result.backend == "baidu"
        assert "bing_cn" not in engine_module._CIRCUIT_FAILURES

    async def test_search_all_fail(self):
        config = {"chain": ["bing_cn"]}
        with patch.object(BingCNProvider, "search", AsyncMock(side_effect=RuntimeError("fail"))):
            with pytest.raises(RuntimeError, match="All search backends failed"):
                await SearchEngine(config).search("test")

    async def test_circuit_opens_and_shared_across_instances(self):
        """连续失败达阈值后熔断；模块级状态跨引擎实例共享。"""
        config = {
            "chain": ["bing_cn", "baidu"],
            "circuit": {"failure_threshold": 1, "cooldown_seconds": 300},
        }
        mock_bing = AsyncMock(side_effect=RuntimeError("boom"))
        with patch.object(BingCNProvider, "search", mock_bing):
            with patch.object(BaiduProvider, "search", AsyncMock(return_value=_ok_response("baidu"))):
                # 第一次：bing_cn 失败触发熔断，降级 baidu 成功
                resp = await SearchEngine(config).search("q")
                assert resp.backend == "baidu"

                # 新实例（模拟下一次工具调用）：bing_cn 处于冷却期直接跳过
                resp2 = await SearchEngine(config).search("q")
                assert resp2.backend == "baidu"
                assert mock_bing.call_count == 1  # 第二次未再尝试

        assert "bing_cn" in engine_module._CIRCUIT_UNTIL

    async def test_circuit_half_open_recovery(self):
        """冷却结束后半开探测，成功即恢复。"""
        config = {
            "chain": ["bing_cn", "baidu"],
            "circuit": {"failure_threshold": 1, "cooldown_seconds": 300},
        }
        mock_bing = AsyncMock(side_effect=RuntimeError("boom"))
        with patch.object(BingCNProvider, "search", mock_bing):
            with patch.object(BaiduProvider, "search", AsyncMock(return_value=_ok_response("baidu"))):
                await SearchEngine(config).search("q")
                assert "bing_cn" in engine_module._CIRCUIT_UNTIL

                # 模拟冷却期结束 → 半开探测成功
                engine_module._CIRCUIT_UNTIL["bing_cn"] = time.monotonic() - 1
                mock_bing.side_effect = None
                mock_bing.return_value = _ok_response("bing_cn")
                resp = await SearchEngine(config).search("q")
                assert resp.backend == "bing_cn"
                assert "bing_cn" not in engine_module._CIRCUIT_UNTIL
                assert "bing_cn" not in engine_module._CIRCUIT_FAILURES

    def test_engine_does_not_import_concrete_providers(self):
        """屏蔽性：引擎源码不得引用 providers 包内具体类。"""
        source = inspect.getsource(engine_module)
        for cls_name in ("BingCNProvider", "BaiduProvider", "BochaProvider",
                         "TavilyProvider", "DoubaoProvider"):
            assert cls_name not in source


# ── ConfigManager search 配置透传 ──────────────────────────────


class TestSearchConfigMigration:
    def test_new_format_not_touched(self, tmp_path):
        from crescent.core.config_manager import ConfigManager

        cfg = {
            "search": {
                "chain": ["tavily", "bing_cn"],
                "providers": {"tavily": {"enabled": True, "api_key": "tvly-1"}},
            }
        }
        path = tmp_path / "global_config.json"
        path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        cm = ConfigManager(config_path=str(path))
        cm.load()

        search = cm.get("search")
        assert search["chain"] == ["tavily", "bing_cn"]
        assert search["providers"]["tavily"]["api_key"] == "tvly-1"
