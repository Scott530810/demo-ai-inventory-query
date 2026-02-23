"""
資料庫操作模組
處理 PostgreSQL 連接、查詢執行和結果格式化
使用連線池提升效能
"""

import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from typing import List, Dict, Any, Optional
from decimal import Decimal
import logging

from .config import DatabaseConfig
from .utils.logger import get_logger


class DatabaseClient:
    """PostgreSQL 資料庫客戶端（連線池版本）"""

    def __init__(self, config: DatabaseConfig, min_conn: int = 2, max_conn: int = 10):
        """
        初始化資料庫客戶端

        Args:
            config: 資料庫配置
            min_conn: 最小連線數
            max_conn: 最大連線數
        """
        self.config = config
        self.logger = get_logger(__name__)
        self._pool: Optional[pool.ThreadedConnectionPool] = None
        self._min_conn = min_conn
        self._max_conn = max_conn
        self._init_pool()

    def _init_pool(self):
        """初始化連線池"""
        try:
            self._pool = pool.ThreadedConnectionPool(
                self._min_conn,
                self._max_conn,
                **self.config.to_dict()
            )
            self.logger.info(f"連線池初始化成功 (min={self._min_conn}, max={self._max_conn})")
        except Exception as e:
            self.logger.error(f"連線池初始化失敗: {str(e)}")
            self._pool = None

    def _get_conn(self):
        """從連線池取得連線"""
        if self._pool is None:
            self._init_pool()
        if self._pool is None:
            raise psycopg2.OperationalError("連線池不可用")
        return self._pool.getconn()

    def _put_conn(self, conn):
        """歸還連線到連線池"""
        if self._pool and conn:
            self._pool.putconn(conn)

    def execute_query(
        self,
        sql: str,
        params: Optional[tuple] = None
    ) -> List[Dict[str, Any]]:
        """
        執行 SQL 查詢

        Args:
            sql: SQL 查詢語句
            params: 查詢參數（可選）

        Returns:
            查詢結果列表

        Raises:
            psycopg2.Error: 資料庫錯誤
        """
        conn = None
        cursor = None

        try:
            conn = self._get_conn()
            cursor = conn.cursor(cursor_factory=RealDictCursor)

            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)

            results = cursor.fetchall()
            self.logger.info(f"查詢成功，返回 {len(results)} 筆結果")
            return [dict(row) for row in results]

        except psycopg2.Error as e:
            self.logger.error(f"資料庫錯誤: {str(e)}")
            raise

        finally:
            if cursor:
                cursor.close()
            self._put_conn(conn)

    def test_connection(self) -> bool:
        """
        測試資料庫連接

        Returns:
            連接是否成功
        """
        conn = None
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT 1;")
            cursor.close()
            self.logger.info("資料庫連接測試成功")
            return True
        except Exception as e:
            self.logger.error(f"資料庫連接測試失敗: {str(e)}")
            return False
        finally:
            self._put_conn(conn)

    def get_inventory_count(self) -> int:
        """
        獲取庫存商品總數

        Returns:
            商品總數
        """
        try:
            results = self.execute_query("SELECT COUNT(*) as count FROM inventory;")
            return results[0]['count'] if results else 0
        except Exception as e:
            self.logger.error(f"獲取庫存總數失敗: {str(e)}")
            return 0

    def close(self):
        """關閉連線池"""
        if self._pool:
            self._pool.closeall()
            self._pool = None
            self.logger.info("連線池已關閉")

    @staticmethod
    def format_results(results: List[Dict[str, Any]], limit: int = 20) -> List[Dict[str, Any]]:
        """
        格式化查詢結果

        Args:
            results: 原始查詢結果
            limit: 最大返回數量

        Returns:
            格式化後的結果
        """
        limited_results = results[:limit] if len(results) > limit else results

        formatted = []
        for row in limited_results:
            formatted_row = {}
            for key, value in row.items():
                if isinstance(value, Decimal):
                    formatted_row[key] = float(value)
                else:
                    formatted_row[key] = value
            formatted.append(formatted_row)

        return formatted
