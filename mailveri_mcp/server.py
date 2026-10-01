import argparse
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

from mailveri_mcp.client import MailVeriClient, MailVeriError


def create_server(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
):
    """Factory function creating the MailVeri MCP Server instance."""
    server_kwargs = {
        "name": "mailveri",
        "instructions": (
            "MailVeri Email Verification Server. "
            "Use these tools to verify single email addresses, check credit balance, "
            "and manage bulk email verification jobs."
        ),
    }

    app = FastMCP(**server_kwargs)

    client = MailVeriClient(api_key=api_key, base_url=base_url)

    @app.tool()
    async def mailveri_verify_email(email: str) -> Dict[str, Any]:
        """Verify a single email address using MailVeri.

        Returns deliverability status:
        - VALID: Mailbox exists and can receive emails
        - INVALID: Mailbox does not exist, disabled, or syntax error
        - DISPOSABLE: Temporary / throwaway email address
        - ROLE_ACCOUNT: Generic company address (e.g. admin@, support@, info@)
        - CATCH_ALL: Domain accepts all incoming emails
        - FULL_INBOX: Mailbox is full
        - UNKNOWN: Mail server could not be reached or timed out

        Also returns the remaining credit balance.

        Rate limit: 1 request per second.
        """
        try:
            return await client.verify_email(email)
        except ValueError as e:
            return {"error": 1, "message": str(e), "email": email}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "email": email}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "email": email}

    @app.tool()
    async def mailveri_get_balance() -> Dict[str, Any]:
        """Check your current verification credit balance on MailVeri.

        Returns the number of remaining credits available for verification.
        """
        try:
            return await client.get_balance()
        except MailVeriError as e:
            return {"error": 1, "message": str(e)}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again."}

    @app.tool()
    async def mailveri_download_batch_result(
        job_id: str,
        format: Optional[str] = None,
        status: Optional[str] = None,
        columns: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get download URL for completed batch verification results.

        Supports downloading the full ZIP archive or custom filtered CSV files.

        Args:
            job_id: The completed batch ID (required).
            format: Result file format ('zip' or 'csv'). Default: 'zip'.
            status: Optional comma-separated deliverability statuses for CSV export
                    (e.g. 'VALID,ROLE_ACCOUNT', 'VALID', 'INVALID', 'DISPOSABLE').
            columns: Optional column structure for CSV export:
                     - 'original': Original file with MailVeri status column (default)
                     - 'compact': Email and Status columns
                     - 'email': Email address only
        """
        try:
            return await client.download_batch_result(
                job_id,
                format=format,
                status=status,
                columns=columns,
            )
        except ValueError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "job_id": job_id}

    @app.tool()
    async def mailveri_verify_batch(emails: List[str], filename: str = "batch.csv") -> Dict[str, Any]:
        """Submit a list of emails for bulk verification (minimum 2 unique emails).

        The list is queued on MailVeri's backend for asynchronous distributed verification.
        Returns a job ID that can be tracked with mailveri_get_batch_status.
        """
        try:
            return await client.verify_batch(emails, filename=filename)
        except ValueError as e:
            return {"error": 1, "message": str(e)}
        except MailVeriError as e:
            return {"error": 1, "message": str(e)}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again."}

    @app.tool()
    async def mailveri_get_batch_status(job_id: str) -> Dict[str, Any]:
        """Check progress and status of an ongoing bulk email verification job.

        Returns percent completion (0 - 100%), current status (QUEUED, PROCESSING, DONE, CANCELED),
        and a secure download link for results when complete.
        """
        try:
            return await client.get_batch_status(job_id)
        except ValueError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "job_id": job_id}

    @app.tool()
    async def mailveri_delete_batch(job_id: str) -> Dict[str, Any]:
        """Cancel or delete a bulk email verification job from your account."""
        try:
            return await client.delete_batch(job_id)
        except ValueError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "job_id": job_id}

    return app


def main():
    """CLI entrypoint for running the MailVeri MCP Server."""
    parser = argparse.ArgumentParser(description="MailVeri Model Context Protocol (MCP) Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default="stdio",
        help="Transport type to use (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind for SSE transport (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to bind for SSE transport (default: 8000)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="MailVeri API Key (visible in process list; prefer MAILVERI_API_KEY env var)",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="MailVeri base API URL (default: https://api.mailveri.com or via MAILVERI_BASE_URL)",
    )

    args = parser.parse_args()

    app = create_server(api_key=args.api_key, base_url=args.base_url)

    if args.transport == "stdio":
        app.run(transport="stdio")
    elif args.transport == "sse":
        app.run(transport="sse", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
