"""
对象存储服务 (MinIO)
"""
import re
import uuid
from datetime import timedelta
from typing import Optional
from minio import Minio
from minio.error import S3Error

from backend.core.config import settings


class OSSService:
    """对象存储服务"""

    def __init__(self):
        self.client = Minio(
            settings.OSS_ENDPOINT.replace("http://", "").replace("https://", ""),
            access_key=settings.OSS_ACCESS_KEY,
            secret_key=settings.OSS_SECRET_KEY,
            secure=settings.OSS_SECURE,
        )
        self.bucket = settings.OSS_BUCKET

    async def init_buckets(self):
        """初始化存储桶（如果不存在则创建）"""
        import asyncio
        def _do_init():
            if self.client.bucket_exists(self.bucket):
                return  # 桶已存在
            self.client.make_bucket(self.bucket)
        try:
            await asyncio.to_thread(_do_init)
        except S3Error as e:
            if e.code == "NoSuchKey":
                return  # COS 返回 NoSuchKey 表示桶不存在但已创建（并发安全），忽略即可
            raise Exception(f"初始化存储桶失败: {str(e)}")

    def generate_object_key(self, filename: str) -> str:
        """生成对象存储键（扩展名仅保留安全字母数字，最长 16 字符）"""
        ext = ""
        if filename and "." in filename:
            raw_ext = filename.rsplit(".", 1)[-1]
            ext = re.sub(r"[^A-Za-z0-9]", "", raw_ext)[:16]
        unique_id = uuid.uuid4().hex
        if ext:
            return f"meetings/{unique_id}.{ext}"
        return f"meetings/{unique_id}"

    async def upload_file(
        self,
        file_data: bytes,
        object_key: str,
        content_type: str = "audio/mpeg",
    ) -> bool:
        """上传文件（异步）"""
        import asyncio

        def _do_upload():
            try:
                from io import BytesIO
                data_stream = BytesIO(file_data)
                self.client.put_object(
                    self.bucket,
                    object_key,
                    data_stream,
                    length=len(file_data),
                    content_type=content_type,
                )
                return True
            except S3Error as e:
                raise Exception(f"上传文件失败: {str(e)}")

        return await asyncio.to_thread(_do_upload)

    async def upload_stream(
        self,
        file_obj,
        object_key: str,
        length: int,
        content_type: str = "audio/mpeg",
    ) -> bool:
        """从可读文件对象流式上传，不把整个文件读进内存

        Args:
            file_obj: 支持 seek/read 的文件对象（如 Starlette UploadFile.file）
            length: 文件总字节数（已知，minio 按此长度读取）
        """
        import asyncio

        def _do_upload():
            try:
                file_obj.seek(0)
                self.client.put_object(
                    self.bucket,
                    object_key,
                    file_obj,
                    length=length,
                    content_type=content_type,
                )
                return True
            except S3Error as e:
                raise Exception(f"上传文件失败: {str(e)}")

        return await asyncio.to_thread(_do_upload)

    async def get_presigned_url(
        self,
        object_key: str,
        bucket: str = None,
        expires: int = 3600,
    ) -> str:
        """获取预签名URL（用于安全播放，异步）"""
        import asyncio

        def _do_get_url():
            try:
                _bucket = bucket if bucket is not None else self.bucket
                url = self.client.presigned_get_object(
                    _bucket,
                    object_key,
                    expires=timedelta(seconds=expires),
                )
                return url
            except Exception as e:
                raise Exception(f"生成预签名URL失败: {str(e)}")

        return await asyncio.to_thread(_do_get_url)

    async def get_stream_url(self, object_key: str, bucket: str = None) -> str:
        """获取流式播放URL（异步）"""
        return await self.get_presigned_url(object_key, bucket, expires=3600)

    async def delete_file(self, object_key: str, bucket: str = None) -> bool:
        """删除文件（异步）"""
        import asyncio

        def _do_delete():
            try:
                _bucket = bucket if bucket is not None else self.bucket
                self.client.remove_object(_bucket, object_key)
                return True
            except S3Error as e:
                raise Exception(f"删除文件失败: {str(e)}")

        return await asyncio.to_thread(_do_delete)

    def get_file_info(self, object_key: str, bucket: str = None) -> dict:
        """获取文件信息（同步）"""
        try:
            _bucket = bucket if bucket is not None else self.bucket
            stat = self.client.stat_object(_bucket, object_key)
            return {
                "size": stat.size,
                "etag": stat.etag,
                "content_type": stat.content_type,
                "last_modified": stat.last_modified,
            }
        except S3Error as e:
            raise Exception(f"获取文件信息失败: {str(e)}")

    async def stat_file(self, object_key: str, bucket: str = None) -> dict:
        """获取文件元信息（异步：大小 / content_type 等）"""
        import asyncio

        def _do_stat():
            try:
                _bucket = bucket if bucket is not None else self.bucket
                stat = self.client.stat_object(_bucket, object_key)
                return {
                    "size": stat.size,
                    "content_type": stat.content_type,
                    "etag": stat.etag,
                    "last_modified": stat.last_modified,
                }
            except S3Error as e:
                raise Exception(f"获取文件信息失败: {str(e)}")

        return await asyncio.to_thread(_do_stat)

    async def get_file_range(
        self, object_key: str, offset: int, length: int, bucket: str = None
    ):
        """按字节范围获取对象流，返回 MinIO 响应对象

        调用方负责在流式消费结束后 finally 中 close() + release_conn()。
        """
        import asyncio

        def _do_get_range():
            try:
                _bucket = bucket if bucket is not None else self.bucket
                return self.client.get_object(
                    _bucket, object_key, offset=offset, length=length
                )
            except S3Error as e:
                raise Exception(f"获取文件分片失败: {str(e)}")

        return await asyncio.to_thread(_do_get_range)

    def check_file_exists(self, object_key: str, bucket: str = None) -> bool:
        """检查文件是否存在（同步）"""
        try:
            _bucket = bucket if bucket is not None else self.bucket
            self.client.stat_object(_bucket, object_key)
            return True
        except S3Error:
            return False

    async def get_file(self, object_key: str, bucket: str = None) -> bytes:
        """下载文件内容（异步）"""
        import asyncio

        def _do_get():
            response = None
            try:
                _bucket = bucket if bucket is not None else self.bucket
                response = self.client.get_object(_bucket, object_key)
                return response.read()
            except S3Error as e:
                raise Exception(f"下载文件失败: {str(e)}")
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                    try:
                        response.release_conn()
                    except Exception:
                        pass

        return await asyncio.to_thread(_do_get)

    async def download_to_file(
        self, object_key: str, bucket: str = None, suffix: str = ""
    ) -> str:
        """流式下载对象到临时文件，返回临时文件路径（调用方负责删除）

        避免把大音频完整读进内存；response 在 finally 中统一关闭并释放连接。
        """
        import asyncio
        import os
        import shutil
        import tempfile

        def _do_download():
            _bucket = bucket if bucket is not None else self.bucket
            response = None
            tmp_path = None
            try:
                response = self.client.get_object(_bucket, object_key)
                fd, tmp_path = tempfile.mkstemp(
                    prefix="meeting_audio_", suffix=suffix or ".bin"
                )
                with os.fdopen(fd, "wb") as f:
                    shutil.copyfileobj(response, f, length=1024 * 1024)
                return tmp_path
            except S3Error as e:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise Exception(f"下载文件失败: {str(e)}")
            except Exception:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                    try:
                        response.release_conn()
                    except Exception:
                        pass

        return await asyncio.to_thread(_do_download)


oss_service = OSSService()