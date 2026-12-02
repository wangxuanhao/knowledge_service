"""Superadministrator-only configuration of document-processing providers."""
# 这里只处理超级管理员的模型提供方配置请求，响应中的可见字段由配置服务统一控制。
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .llm_models import _PrivateValidationRoute, _superadmin
from ..services.runtime_model_config import RuntimeModelConfig


# embedding 把文本转为检索用的向量。image-ocr 从图片中提取可搜索的文本。
# 它们各自拥有 .env 键空间，路径参数只接受这两项，从而将配置读写限定在文档处理所需的范围。
Provider = Literal['embedding', 'image-ocr']


# backend 让调用方选择本机实现或外部接口。外部接口参数按提供方能力校验。
# 维度对应向量的长度，协议对应图片 OCR 调用的报文格式。服务层处理提供方各自的约束。
class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    backend: Literal['local', 'external']
    url: str = Field(default='', max_length=2048)
    model: str = Field(default='', max_length=256)
    dimension: int | None = Field(default=None, strict=True, ge=1, le=65_536)
    protocol: Literal['blocks', 'deepseek-chat'] | None = None
    api_key: str = Field(default='', repr=False, max_length=8192)


def register(app, path):
    settings = RuntimeModelConfig(path)
    router = APIRouter(prefix='/api/model-runtime', dependencies=[Depends(_superadmin)],
                       route_class=_PrivateValidationRoute)

    # 供超级管理员打开提供方设置表单时读取配置。服务合并当前环境值和 .env 中非空的已保存值。
    # 返回模式、地址、模型及适用的维度或协议，凭据只以 has_api_key 标记呈现。
    # 配置文件打不开或编码异常时用 503 告知服务暂时无法读取设置，便于界面提供明确反馈。
    @router.get('/{provider}')
    def get_config(provider: Provider):
        try:
            return settings.read(provider)
        except (OSError, UnicodeError):
            raise HTTPException(503, '无法读取服务配置文件') from None

    # 选择本地或外部处理并保存指定提供方的 .env 设置。切回本地时保留已有外部参数，方便以后恢复。
    # 外部向量的维度需符合已配置的 Milvus 索引，兼容检查可避免写入不匹配的向量。密钥留空会沿用旧值。
    # 返回的是刚保存的公开配置。运行中的处理组件何时使用新值取决于启动时的配置装载。
    # 400 表示提供方参数或配置写入条件需修正，503 表示配置文件暂不可读写。
    @router.patch('/{provider}')
    def update_config(provider: Provider, body: ProviderConfig):
        try:
            return settings.save(provider, **body.model_dump())
        except (OSError, UnicodeError):
            raise HTTPException(503, '无法写入服务配置文件') from None
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    app.include_router(router)
