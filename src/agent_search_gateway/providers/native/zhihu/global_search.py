"""Zhihu global_search endpoint."""

from .common import ZhihuClient


class GlobalSearch(ZhihuClient):
    operation = "global_search"
