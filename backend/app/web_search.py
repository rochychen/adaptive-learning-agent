import logging
import os
from urllib.parse import urlsplit

from .errors import DomainError

logger = logging.getLogger(__name__)


def _search_error(exc):
    from requests.exceptions import ConnectionError, HTTPError, InvalidHeader
    from tavily.errors import BadRequestError, ForbiddenError, InvalidAPIKeyError, TimeoutError, UsageLimitExceededError

    if isinstance(exc, (InvalidAPIKeyError, InvalidHeader, UnicodeEncodeError)):
        return DomainError(502, "WEB_SEARCH_AUTH", "Tavily 拒绝了密钥，请检查容器中的 TAVILY_API_KEY")
    if isinstance(exc, ForbiddenError):
        return DomainError(502, "WEB_SEARCH_FORBIDDEN", "Tavily 拒绝了请求，请检查账户权限或用量上限")
    if isinstance(exc, UsageLimitExceededError):
        return DomainError(503, "WEB_SEARCH_RATE_LIMIT", "Tavily 请求达到频率或用量限制，请稍后重试并检查账户用量")
    if isinstance(exc, TimeoutError):
        return DomainError(504, "WEB_SEARCH_TIMEOUT", "连接 Tavily 超时，请检查容器网络后重试")
    if isinstance(exc, ConnectionError):
        return DomainError(502, "WEB_SEARCH_CONNECTION", "容器无法连接 Tavily，请检查 Docker 的网络或代理")
    if isinstance(exc, BadRequestError) or (
        isinstance(exc, HTTPError) and exc.response is not None and exc.response.status_code == 422
    ):
        return DomainError(422, "WEB_SEARCH_BAD_QUERY", "Tavily 拒绝了搜索请求，请缩短或调整搜索主题")
    return DomainError(502, "WEB_SEARCH_FAILED", "Tavily 搜索失败，请查看服务日志中的错误类型")


def search_web(query):
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise DomainError(503, "WEB_SEARCH_NOT_CONFIGURED", "联网搜索尚未配置，请设置 TAVILY_API_KEY")
    try:
        from tavily import TavilyClient

        response = TavilyClient(api_key=api_key).search(
            query=query, search_depth="advanced", max_results=5, timeout=15,
        )
    except ImportError as exc:
        logger.warning("Tavily SDK import failed: %s", type(exc).__name__)
        raise DomainError(503, "WEB_SEARCH_DEPENDENCY", "Tavily 依赖未能加载，请重新构建后端镜像") from exc
    except Exception as exc:
        error = _search_error(exc)
        logger.warning("Tavily search failed: %s (%s)", error.code, type(exc).__name__)
        raise error from exc
    results = response.get("results") if isinstance(response, dict) else None
    if not isinstance(results, list):
        raise DomainError(502, "WEB_SEARCH_FAILED", "联网搜索返回异常，请稍后重试")
    sources = []
    seen = set()
    for result in results[:5]:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        excerpt = " ".join(str(result.get("content") or "").split())[:600]
        try:
            parts = urlsplit(url)
            valid_url = (
                parts.scheme in {"https", "http"} and parts.hostname and not parts.username
                and parts.password is None and len(url) <= 2048 and not any(c.isspace() for c in url)
            )
        except ValueError:
            valid_url = False
        if not valid_url or url in seen or len(excerpt) < 16:
            continue
        seen.add(url)
        title = " ".join(str(result.get("title") or parts.hostname).split())[:160]
        sources.append({"title": title, "url": url, "excerpt": excerpt})
    if not sources:
        raise DomainError(422, "WEB_SEARCH_NO_RESULTS", "联网搜索未找到可用依据，请换一个更具体的主题")
    return sources
