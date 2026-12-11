import json
import logging
from typing import Any

import httpx

from . import Tool, ToolResult
from .security import check_web_domain_policy, validate_url

log = logging.getLogger(__name__)


class HTTPTool(Tool):
    name = "http"
    description = (
        "Make HTTP requests (GET, POST, PUT, DELETE, PATCH). "
        "Use this to interact with REST APIs, fetch web content, "
        "or test endpoints."
    )
    parameters = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "method": {
                "type": "string",
                "enum": ["GET", "POST", "PUT", "DELETE", "PATCH"],
                "description": "HTTP method to use",
            },
            "url": {
                "type": "string",
                "description": "Request URL",
            },
            "headers": {
                "type": "object",
                "description": "HTTP headers as key-value pairs",
            },
            "params": {
                "type": "object",
                "description": "Query parameters",
            },
            "body": {
                "type": "string",
                "description": "Request body (for POST, PUT, PATCH)",
            },
            "json": {
                "type": "object",
                "description": "JSON body to send (alternative to body)",
            },
            "timeout": {
                "type": "number",
                "description": "Request timeout in seconds (default: 30)",
            },
        },
        "required": ["method", "url"],
    }

    def __init__(self):
        self.max_response_chars = 50000

    async def execute(self, method: str, url: str, headers: dict | None = None,
                     params: dict | None = None, body: str | None = None,
                     json_data: dict | None = None, timeout: float = 30.0) -> ToolResult:
        try:
            method = method.upper()

            # Validate URL
            if not url.startswith(("http://", "https://")):
                return ToolResult(
                    output="Error: URL must start with http:// or https://",
                    error=True
                )

            # Block SSRF to private/internal networks
            if not validate_url(url):
                return ToolResult(
                    output=f"Error: URL '{url}' targets a private or internal network and is not allowed",
                    error=True
                )
            allowed, reason = check_web_domain_policy(url)
            if not allowed:
                return ToolResult(
                    output=(
                        f"Error: URL '{url}' blocked by web domain policy: {reason}. "
                        "Ask the user to approve this domain or add it to [tools].allowed_web_domains."
                    ),
                    error=True,
                )

            # Build request kwargs
            kwargs: dict[str, Any] = {
                "timeout": timeout,
            }

            if headers:
                kwargs["headers"] = headers

            if params:
                kwargs["params"] = params

            if body:
                kwargs["content"] = body
            elif json_data:
                kwargs["json"] = json_data

            # Make request via the shared client so redirects are followed with
            # SSRF re-validation on every hop, and connection pooling is reused
            # instead of building a throwaway client per call.
            from .webfetch import _get_fetch_client

            client = _get_fetch_client()
            response = await client.request(method, url, **kwargs)

            # Format response
            output = self._format_response(response)
            return ToolResult(output=output)

        except httpx.TimeoutException:
            return ToolResult(output=f"Error: Request timed out after {timeout}s", error=True)
        except httpx.ConnectError as e:
            return ToolResult(output=f"Error: Could not connect to {url}: {e}", error=True)
        except httpx.HTTPStatusError as e:
            return ToolResult(
                output=f"Error: HTTP {e.response.status_code} - {e.response.text[:1000]}",
                error=True
            )
        except Exception as e:
            log.exception("HTTP request failed")
            return ToolResult(output=f"HTTP request error: {e}", error=True)

    def _format_response(self, response: httpx.Response) -> str:
        """Format HTTP response for display."""
        from ..content_safety import extract_visible_text_from_html, wrap_untrusted_content

        lines = [
            f"**HTTP {response.status_code} {response.reason_phrase}**",
            f"URL: {response.url}",
            f"Method: {response.request.method}",
        ]

        # Add response headers
        if response.headers:
            lines.append("\n**Response Headers:**")
            for key, value in list(response.headers.items())[:10]:  # Limit headers
                lines.append(f"  {key}: {value}")

        content_type = response.headers.get("content-type", "")
        notices: list[str] = []
        if "json" in content_type:
            try:
                json_data = response.json()
                body = json.dumps(json_data, indent=2)
                body_label = "JSON"
            except json.JSONDecodeError:
                body = response.text
                body_label = "text"
        elif "text/html" in content_type:
            body, notices = extract_visible_text_from_html(response.text)
            body_label = "HTML (visible text extracted; hidden/comments removed)"
        else:
            body = response.text
            body_label = "text"

        lines.append(
            "\n**Response Body (untrusted data):**\n"
            + wrap_untrusted_content(
                body,
                source="http",
                origin=str(response.url),
                content_type=f"{content_type or 'unknown'}; {body_label}",
                notices=notices,
                max_chars=self.max_response_chars,
            )
        )
        return "\n".join(lines)
