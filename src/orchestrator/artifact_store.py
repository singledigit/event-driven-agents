"""Artifact storage for saving phase outputs as markdown to S3 with presigned URLs."""

import json
import os

import boto3
from botocore.config import Config as BotocoreConfig

_s3_client = boto3.client(
    "s3",
    region_name=os.environ.get("AWS_REGION", "us-west-2"),
    config=BotocoreConfig(
        signature_version="s3v4",
        s3={"addressing_style": "virtual"},
    ),
)

PRESIGN_EXPIRY = 7 * 24 * 3600  # 7 days


def _output_to_markdown(phase: str, output: dict) -> str:
    """Convert a phase output dict to readable markdown."""
    title = phase.replace("_", " ").title()
    lines = [f"# {title}\n"]

    for key, value in output.items():
        label = key.replace("_", " ").title()

        if isinstance(value, list):
            lines.append(f"## {label}\n")
            for item in value:
                if isinstance(item, dict):
                    lines.append("---\n")
                    for k, v in item.items():
                        k_label = k.replace("_", " ").title()
                        if k in ("code",):
                            lang = item.get("language", "")
                            lines.append(f"**{k_label}:**\n\n```{lang}\n{v}\n```\n")
                        else:
                            lines.append(f"**{k_label}:** {v}\n")
                else:
                    lines.append(f"- {item}")
            lines.append("")

        elif isinstance(value, dict):
            lines.append(f"## {label}\n")
            for k, v in value.items():
                lines.append(f"- **{k}:** {v}")
            lines.append("")

        else:
            lines.append(f"## {label}\n")
            lines.append(f"{value}\n")

    return "\n".join(lines)


def upload_artifact(run_id: str, phase: str, output: dict) -> str:
    """Upload phase output as markdown to S3 and return a presigned URL.

    Args:
        run_id: The pipeline run ID.
        phase: The phase name (e.g. "research", "demo_code").
        output: The phase output dict.

    Returns:
        A presigned URL valid for 7 days.
    """
    bucket = os.environ["ARTIFACT_BUCKET"]
    key = f"{run_id}/{phase}.md"
    markdown = _output_to_markdown(phase, output)

    _s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=markdown.encode("utf-8"),
        ContentType="text/markdown; charset=utf-8",
    )

    url = _s3_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=PRESIGN_EXPIRY,
    )

    return url


def upload_summary(run_id: str, topic: str, phase_outputs: dict) -> str:
    """Upload a combined summary of all phase outputs as a single markdown file.

    Args:
        run_id: The pipeline run ID.
        topic: The pipeline topic.
        phase_outputs: Dict mapping phase name strings to output dicts.

    Returns:
        A presigned URL valid for 7 days.
    """
    bucket = os.environ["ARTIFACT_BUCKET"]
    key = f"{run_id}/summary.md"

    sections = [f"# Content Prep Summary\n", f"**Topic:** {topic}\n", f"**Run ID:** {run_id}\n", "---\n"]
    for phase, output in phase_outputs.items():
        sections.append(_output_to_markdown(phase, output))
        sections.append("\n---\n")

    markdown = "\n".join(sections)

    _s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=markdown.encode("utf-8"),
        ContentType="text/markdown; charset=utf-8",
    )

    return _s3_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=PRESIGN_EXPIRY,
    )
