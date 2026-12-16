"""Refresh marks without changing a manual portfolio's holdings revision."""
from __future__ import annotations

import copy
import json
import os
import threading

from broker import Toss, refresh_toss_prices, value_snapshot
from common import age_seconds, load_config, now, write_private
from research_runtime import refresh_public_prices


REFRESH_COOLDOWN_SECONDS = 45


def read_marks(directory):
    try:
        data = json.loads((directory / 'current_quotes.json').read_text(encoding='utf-8'))
        if (isinstance(data['snapshot'], dict) and isinstance(data['refresh'], dict)
                and age_seconds(data['refresh']['checked_at']) is not None):
            return data
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


class ManualQuotes:
    def __init__(self, config_path):
        self.config_path = config_path
        self.lock = threading.Lock()
        self.active = None
        self.broker = None

    def status(self, directory, marks):
        refresh = marks['refresh'] if marks else {'status': 'idle'}
        with self.lock:
            return {**refresh, 'running': self.active == directory}

    def start(self, directory, holdings):
        with self.lock:
            if self.active is not None:
                return
            marks = read_marks(directory)
            seconds_since_check = age_seconds(marks['refresh']['checked_at']) if marks else None
            if seconds_since_check is not None and 0 <= seconds_since_check < REFRESH_COOLDOWN_SECONDS:
                return
            self.active = directory
        try:
            threading.Thread(target=self.refresh, args=(directory, holdings, marks), daemon=True).start()
        except RuntimeError:
            with self.lock:
                self.active = None
            raise

    def refresh(self, directory, holdings, marks):
        checked = set()
        seed = copy.deepcopy(marks['snapshot'] if marks else holdings)
        seed.pop('snapshot_warnings', None)
        result = seed
        try:
            try:
                if os.getenv('TOSS_CLIENT_ID') and os.getenv('TOSS_CLIENT_SECRET'):
                    if self.broker is None:
                        self.broker = Toss()
                    result = refresh_toss_prices(seed, self.broker, checked=checked)
                result = refresh_public_prices(result, load_config(self.config_path), checked=checked)
            except (ValueError, OSError, RuntimeError):
                result.setdefault('snapshot_warnings', []).append('시세 조회를 마치지 못했습니다. 확인된 마지막 값을 표시합니다.')

            missing = [row['symbol'] for row in holdings['positions'] if row['symbol'] not in checked]
            fx_missing = any(row['currency'] == 'USD' for row in holdings['positions']) and None not in checked
            status = 'unavailable' if not checked else 'partial' if missing or fx_missing else 'updated'
            valued = value_snapshot(result)
            write_private(directory / 'current_quotes.json', {
                'snapshot': valued,
                'refresh': {'status': status, 'checked_at': now(), 'missing_symbols': missing, 'fx_missing': fx_missing},
            })
        except (OSError, ValueError):
            print('수기 포트폴리오 시세 저장 실패', flush=True)
        finally:
            with self.lock:
                self.active = None
