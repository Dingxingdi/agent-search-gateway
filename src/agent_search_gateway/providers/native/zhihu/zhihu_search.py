"""Zhihu zhihu_search endpoint."""

from .common import ZhihuClient


class ZhihuSearch(ZhihuClient):
    operation = "zhihu_search"
