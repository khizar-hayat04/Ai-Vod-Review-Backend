import os
from functools import lru_cache
from typing import Any, Dict, List

import boto3
from botocore.config import Config


def r2_configuration() -> Dict[str, str]:
    required = {
        'R2_ENDPOINT': os.environ.get('R2_ENDPOINT', '').strip(),
        'R2_ACCESS_KEY_ID': os.environ.get('R2_ACCESS_KEY_ID', '').strip(),
        'R2_SECRET_ACCESS_KEY': os.environ.get('R2_SECRET_ACCESS_KEY', '').strip(),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(f'R2 is not configured; missing: {", ".join(missing)}')
    return {
        **required,
        'R2_BUCKET_NAME': os.environ.get('R2_BUCKET_NAME', 'vodly-videos').strip() or 'vodly-videos',
        'R2_REGION': os.environ.get('R2_REGION', 'auto').strip() or 'auto',
    }


@lru_cache(maxsize=1)
def r2_client():
    config = r2_configuration()
    return boto3.client(
        's3',
        endpoint_url=config['R2_ENDPOINT'],
        aws_access_key_id=config['R2_ACCESS_KEY_ID'],
        aws_secret_access_key=config['R2_SECRET_ACCESS_KEY'],
        region_name=config['R2_REGION'],
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}),
    )


def bucket_name() -> str:
    return r2_configuration()['R2_BUCKET_NAME']


def initiate_multipart(object_key: str, content_type: str, metadata: Dict[str, str]) -> str:
    response = r2_client().create_multipart_upload(
        Bucket=bucket_name(),
        Key=object_key,
        ContentType=content_type,
        Metadata=metadata,
    )
    return str(response['UploadId'])


def sign_part(object_key: str, r2_upload_id: str, part_number: int) -> str:
    return str(r2_client().generate_presigned_url(
        'upload_part',
        Params={
            'Bucket': bucket_name(),
            'Key': object_key,
            'UploadId': r2_upload_id,
            'PartNumber': part_number,
        },
        ExpiresIn=3600,
    ))


def list_parts(object_key: str, r2_upload_id: str) -> List[Dict[str, Any]]:
    response = r2_client().list_parts(
        Bucket=bucket_name(),
        Key=object_key,
        UploadId=r2_upload_id,
    )
    return list(response.get('Parts') or [])


def finish_multipart(
    object_key: str,
    r2_upload_id: str,
    parts: List[Dict[str, Any]],
) -> None:
    r2_client().complete_multipart_upload(
        Bucket=bucket_name(),
        Key=object_key,
        UploadId=r2_upload_id,
        MultipartUpload={'Parts': parts},
    )


def cancel_multipart(object_key: str, r2_upload_id: str) -> None:
    r2_client().abort_multipart_upload(
        Bucket=bucket_name(),
        Key=object_key,
        UploadId=r2_upload_id,
    )


def head_object(object_key: str) -> Dict[str, Any]:
    return r2_client().head_object(Bucket=bucket_name(), Key=object_key)


def read_object_prefix(object_key: str, length: int) -> bytes:
    return read_object_range(object_key, 0, length)


def read_object_range(object_key: str, start: int, length: int) -> bytes:
    response = r2_client().get_object(
        Bucket=bucket_name(),
        Key=object_key,
        Range=f'bytes={start}-{start + length - 1}',
    )
    with response['Body'] as stream:
        return stream.read(length)


def signed_get_url(object_key: str) -> str:
    return str(r2_client().generate_presigned_url(
        'get_object',
        Params={'Bucket': bucket_name(), 'Key': object_key},
        ExpiresIn=3600,
    ))
