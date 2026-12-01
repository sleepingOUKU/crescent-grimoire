"""知识库路由的请求/响应 Pydantic 模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class CollectionCreateRequest(BaseModel):
    """创建知识库集合请求。"""

    name: str = Field(description="知识库名称（目录名，必填）")
    description: str = Field(default="", description="描述（可选，建议填，供自动选库）")
    keywords: list[str] = Field(default_factory=list, description="关键词（可选，建议填）")


class UrlIngestRequest(BaseModel):
    """URL 摄入请求。"""

    url: str = Field(description="网页 URL")
    collection: str | None = Field(default=None, description="目标集合（默认 default）")
    tags: list[str] = Field(default_factory=list)


class TextIngestRequest(BaseModel):
    """文本摄入请求。"""

    title: str = Field(description="文档标题")
    text: str = Field(description="正文内容")
    collection: str | None = Field(default=None)
    tags: list[str] = Field(default_factory=list)


class RebuildRequest(BaseModel):
    """全量重建请求。"""

    collection: str | None = Field(default=None, description="目标集合（默认 default）")


class SearchRequest(BaseModel):
    """检索测试请求。"""

    query: str = Field(description="检索问题")
    collection: str | None = Field(default=None)
    top_n: int | None = Field(default=None, ge=1, le=20)
