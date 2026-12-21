
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import config as settings

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from config import R2_ACCESS_KEY, R2_SECRET_KEY, R2_ACCOUNT_ID, R2_BUCKET_NAME, R2_ENDPOINT
from media_playback import r2_public_url
import httpx
from fastapi import HTTPException
import mimetypes

class R2Client:
    def __init__(self, *, client_config: Config | None = None):
        config = Config(signature_version='s3v4')
        self.r2_client = boto3.client(
            's3',
            aws_access_key_id=R2_ACCESS_KEY,
            aws_secret_access_key=R2_SECRET_KEY,
            endpoint_url=R2_ENDPOINT,
            region_name='auto',
            config=config.merge(client_config) if client_config is not None else config
        )
        self.account_id = R2_ACCOUNT_ID
        self.end_point = R2_ENDPOINT
        self.bucket_name = R2_BUCKET_NAME

    def list_object_keys(self, prefix: str):
        pages = self.r2_client.get_paginator('list_objects_v2').paginate(Bucket=self.bucket_name, Prefix=prefix)
        for page in pages:
            for item in page.get('Contents', []):
                yield item['Key']

    def get_content_type(self, file_path: str) -> str | None:
        """根据文件路径/文件名获取Content‑Type"""
        # strict=False 识别非标准后缀
        content_type, _ = mimetypes.guess_type(file_path, strict=False)
        return content_type
    
    async def get_r2_upload_url(self, suffix: str):
        try:
            file_name = self.generate_filename(suffix)
            object_key = f'uploads/{self.generate_filename(file_name.split(".")[-1])}'
            # content_type = self.get_content_type(file_name)

            # 生成PUT预签名URL
            upload_url = self.r2_client.generate_presigned_url(
                ClientMethod="put_object",
                Params={
                    "Bucket": self.bucket_name,
                    "Key": object_key,
                    # ⚠️ 重要：这里不要写ContentType！
                    # 如果在这里写content_type，前端PUT请求必须严格带上一模一样的Content‑Type，否则签名不匹配
                },
                ExpiresIn=3600,
            )
            public_url = r2_public_url(object_key)

            return {
                "upload_url": upload_url,
                "public_url": public_url
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"生成预签名失败:{str(e)}")

    # 后端PUT上传示例
    async def put_file_to_r2(self, upload_url, file_bytes, content_type):
        async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
            resp = await client.put(
                upload_url,
                content=file_bytes,
                headers={"Content-Type": content_type}
            )
            return resp


    # 后端PUT上传示例
    async def upload_bytes(self, file_bytes: str, object_key: str):
        try:
            self.r2_client.put_object(
                Bucket=R2_BUCKET_NAME,
                Key=object_key,
                Body=file_bytes
            )
            file_url = r2_public_url(object_key)
            return file_url
        except Exception as e:
            raise HTTPException(500, f"R2上传失败: {str(e)}")
    
    # 删除桶内文件
    def delete_file(self, object_key: str):
        self.r2_client.delete_object(Bucket=self.bucket_name, Key=object_key)
    
    # 判断文件是否存在
    def file_exists(self, object_key: str) -> bool:
        try:
            self.r2_client.head_object(Bucket=self.bucket_name, Key=object_key)
            return True
        except ClientError:
            return False

    def generate_filename(self, suffix: str) -> str:
        return f"{uuid.uuid4()}.{suffix}"

    async def upload_and_get_link(self, file_bytes: bytes, file_name: str) -> dict:
        object_key = f'uploads/{self.generate_filename(file_name.split(".")[-1])}'
        public_url = await self.upload_bytes(file_bytes, object_key)
        return {
            "url": public_url,
            "object_key": object_key
        }


class PrivateMediaR2Client:
    def __init__(self):
        self.bucket = settings.PRIVATE_UPLOAD_R2_BUCKET
        access_key = settings.PRIVATE_UPLOAD_R2_ACCESS_KEY
        secret_key = settings.PRIVATE_UPLOAD_R2_SECRET_KEY
        if not self.bucket or self.bucket == settings.R2_BUCKET_NAME or not access_key or not secret_key:
            raise ValueError('Private media requires a separate R2 bucket and credentials')
        endpoint = urlsplit(settings.R2_ENDPOINT)
        if (endpoint.scheme != 'https' or not endpoint.hostname
                or not endpoint.hostname.endswith('.r2.cloudflarestorage.com')
                or endpoint.netloc != endpoint.hostname or endpoint.path not in ('', '/')
                or endpoint.query or endpoint.fragment):
            raise ValueError('Private media requires an HTTPS R2 S3 API endpoint')
        self.client = boto3.client(
            's3', endpoint_url=settings.R2_ENDPOINT, region_name='auto',
            aws_access_key_id=access_key, aws_secret_access_key=secret_key,
            config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                          request_checksum_calculation='when_required'),
        )

    def upload_video(self, file, filename, content_type):
        suffix = Path(filename or '').suffix.lower()
        if not re.fullmatch(r'\.[a-z0-9]{1,10}', suffix):
            suffix = '.bin'
        key = f'uploads/{uuid.uuid4()}{suffix}'
        file.seek(0)
        self.client.upload_fileobj(file, self.bucket, key, ExtraArgs={'ContentType': content_type})
        return key

    def preview_url(self, key):
        return self.client.generate_presigned_url(
            'get_object', Params={'Bucket': self.bucket, 'Key': key}, ExpiresIn=900, HttpMethod='GET',
        )
