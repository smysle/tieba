#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""贴吧工具箱统一后端模块（零第三方依赖，Python 3.9+ 标准库）。"""
from __future__ import annotations

import os
from typing import Optional


class ToolboxError(RuntimeError):
    """统一业务异常基类，可直接映射为 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 400, code: str = "toolbox_error") -> None:
        super().__init__(message)
        self.message = str(message)
        self.status_code = int(status_code)
        self.code = str(code or "toolbox_error")


class ProfileError(ToolboxError):
    """贴吧 / 网易云用户资料查询异常。"""

    def __init__(self, message: str, status_code: int = 400, code: str = "profile_error") -> None:
        super().__init__(message, status_code=status_code, code=code)


class LotteryServiceError(ToolboxError):
    """Web 抽奖与公证核验异常。"""

    def __init__(self, message: str, status_code: int = 400, code: str = "lottery_error") -> None:
        super().__init__(message, status_code=status_code, code=code)


def safe_confined_path(base_dir: str, *parts: str, allow_base: bool = False) -> Optional[str]:
    """将相对路径段严格限制在 base_dir 真实目录内，阻止目录穿越与符号链接逃逸。

    返回规范化绝对路径；若任一路段含非法字符或越界，返回 None。
    """
    if not base_dir:
        return None
    for part in parts:
        if not isinstance(part, str) or not part or "\x00" in part:
            return None
        if os.path.isabs(part):
            return None
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(os.path.join(base_real, *parts))
    try:
        common = os.path.commonpath([base_real, target_real])
    except ValueError:
        return None
    if common != base_real:
        return None
    if not allow_base and target_real == base_real:
        return None
    return target_real


def confine_path(base_dir: str, path: str, *, allow_base: bool = False) -> Optional[str]:
    """校验给定路径（相对或绝对）经 realpath 解析后严格位于 base_dir 内，越界返回 None。"""
    if not base_dir or not isinstance(path, str) or not path or "\x00" in path:
        return None
    base_real = os.path.realpath(base_dir)
    candidate = path if os.path.isabs(path) else os.path.join(base_real, path)
    target_real = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([base_real, target_real])
    except ValueError:
        return None
    if common != base_real:
        return None
    if not allow_base and target_real == base_real:
        return None
    return target_real
