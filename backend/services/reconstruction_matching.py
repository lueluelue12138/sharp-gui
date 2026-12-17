"""用 COLMAP 已提取的 SIFT 做轻量视图检索，再交给原生匹配器验证候选。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np


def read_database(database):
    """调用方只在原生命令退出后读其私有数据库，不创建空数据库。"""
    return closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True))


def _unit(array):
    return array / np.maximum(np.linalg.norm(array, axis=-1, keepdims=True), 1e-8)


def _signatures(database, names, cancelled):
    """同一场景内生成共享词汇与 VLAD 向量。每图最多读取 1024 条描述子。"""
    with read_database(database) as db:
        ids = dict(db.execute('SELECT name, image_id FROM images'))

        def samples(name, count):
            # 此版本 SIFT 在同一尺度内按扫描线分块，首段特征经常只覆盖画面一角。
            # 末段包含较大尺度的关键点，对远距离回环和变焦补拍更稳定。
            row = db.execute('SELECT cols, substr(data, -?) FROM descriptors WHERE image_id=?',
                             (count * 128, ids[name])).fetchone()
            if not row or row[0] != 128 or not row[1]:
                return np.empty((0, 128), dtype=np.float32)
            return _unit(np.frombuffer(row[1], dtype=np.uint8).reshape(-1, 128).astype(np.float32))

        # 均匀抽取少量图，避免受输入顺序或高纹理单图支配。不依赖外部词汇树或在线服务。
        exemplars = {}
        for index in np.linspace(0, len(names) - 1, min(64, len(names)), dtype=int):
            if cancelled():
                raise InterruptedError
            exemplars[index] = samples(names[index], 1024)
        pool = np.concatenate([features[::8] for features in exemplars.values()])
        if not len(pool):
            return np.zeros((len(names), 1), dtype=np.float32)
        rng = np.random.default_rng(42)
        words = pool[rng.choice(len(pool), min(len(pool), 64), replace=False)]
        # 少量球面 k-means 迭代使词典适配本次拍摄，无需在磁盘缓存场景信息。
        for _ in range(3):
            labels = (pool @ words.T).argmax(axis=1)
            order = np.argsort(labels)
            unique, starts = np.unique(labels[order], return_index=True)
            words[unique] = _unit(np.add.reduceat(pool[order], starts, axis=0))
        transposed = words.T.copy()
        signatures = np.zeros((len(names), len(words), 128), dtype=np.float32)
        for index, name in enumerate(names):
            if cancelled():
                raise InterruptedError
            features = exemplars[index] if index in exemplars else samples(name, 1024)
            if not len(features):
                continue
            labels = (features @ transposed).argmax(axis=1)
            order = np.argsort(labels)
            unique, starts = np.unique(labels[order], return_index=True)
            residuals = features - words[labels]
            signatures[index, unique] = np.add.reduceat(residuals[order], starts, axis=0)
        matrix = _unit(signatures).reshape(len(names), -1)
        # 消除本场景中所有视角共有的背景响应。
        matrix -= matrix.mean(axis=0)
        return _unit(matrix)


def write_pairs(data_dir, groups, *, old_names=(), broaden=False, cancelled=lambda: False):
    """序列内部保留邻近和指数跨度；跨组/补拍按外观检索，绝不重复旧图间匹配。"""
    root = Path(data_dir)
    prior = sorted(old_names)
    names = prior.copy()
    for group in groups:
        names.extend(group['names'])
    if len(set(names)) != len(names) or not names:
        raise ValueError('Missing or duplicate reconstruction view')
    pairs = set()
    queries = []

    def pair(i, j):
        if i != j:
            pairs.add((min(i, j), max(i, j)))

    start = len(prior)
    for group in groups:
        size = len(group['names'])
        stop = start + size
        sequential = group['sequential']
        if group.get('exhaustive') or size <= (60 if sequential else 100) or (broaden and size <= 240):
            for i in range(start, stop):
                for j in range(i + 1, stop):
                    pair(i, j)
        elif sequential:
            # 补上等比采样漏掉的短基线视角，远距离视角使用检索。
            for i in range(start, stop):
                for delta in ((1, 2, 3, 4, 6, 8, 12, 16) if not broaden else (*range(1, 13), 16, 32, 64)):
                    if i + delta < stop:
                        pair(i, i + delta)
                if (i - start) % (2 if broaden else 4) == 0 or i == stop - 1:
                    queries.append((i, start, stop, 20 if broaden else 10, 16))
            pair(start, stop - 1)
        else:
            # 散图按相似度选择，不依赖文件名恰好按拍摄顺序排列。
            for i in range(start, stop):
                queries.append((i, start, stop, 64 if broaden else 32, 0))
                for j in range(i + 1, min(i + 4, stop)):
                    pair(i, j)

        if start:
            # 每张新增图都与原场景建立候选联系，旧图数量不吞掉新增视角的配额。
            if size * start <= (16000 if broaden else 3600):
                for i in range(start, stop):
                    for j in range(start):
                        pair(i, j)
            else:
                queries.extend((i, 0, start, 60 if broaden else 30, 0) for i in range(start, stop))
        start = stop

    if queries:
        vectors = _signatures(root / 'colmap' / 'database.db', names, cancelled)
        # 小批量点积，避免长序列构建完整 N×N 矩阵。
        for offset in range(0, len(queries), 64):
            if cancelled():
                raise InterruptedError
            batch = queries[offset:offset + 64]
            scores = vectors[[query[0] for query in batch]] @ vectors.T
            for row, (i, first, last, count, exclude) in zip(scores, batch):
                selected = []
                for j in np.argsort(-row[first:last], kind='stable') + first:
                    if abs(i - j) <= exclude:
                        continue
                    # 同一段视频的相邻帧高度相似，不能让同一小段占满回环配额。
                    if exclude and any(abs(j - previous) <= (1 if broaden else 2) for previous in selected):
                        continue
                    pair(i, int(j))
                    selected.append(j)
                    if len(selected) == count:
                        break

    output = root / 'nonlocal-pairs.txt'
    with output.open('w', encoding='utf-8', newline='\n') as stream:
        for i, j in sorted(pairs):
            stream.write(f'{names[i]} {names[j]}\n')
    return {'strategy': 'sift-vlad' if queries else 'exhaustive', 'candidate_pairs': len(pairs),
            'retrieval_queries': len(queries), 'prior_views': len(prior), 'broadened': broaden}


def mapper_options(database, *, caspar_available):
    """仅对本流水线创建的普通相机、大规模已验证匹配启用全局 GPU BA。"""
    with read_database(database) as db:
        keypoints = db.execute('SELECT COALESCE(SUM(rows),0) FROM keypoints').fetchone()[0]
        matches = db.execute('SELECT COALESCE(SUM(rows),0) FROM two_view_geometries').fetchone()[0]
        models = {row[0] for row in db.execute('SELECT DISTINCT model FROM cameras')}
    use_gpu = (caspar_available and min(keypoints, matches) >= 2_000_000
               and bool(models) and models.issubset({1, 2}))
    args = []
    if caspar_available:
        args += ['--Mapper.ba_global_frames_ratio', '1.30', '--Mapper.ba_global_points_ratio', '1.30']
    if use_gpu:
        args += ['--Mapper.ba_local_backend', 'CERES', '--Mapper.ba_global_backend', 'CASPAR',
                 '--Mapper.ba_gpu_index', '0']
    return args, {'keypoints': keypoints, 'verified_matches': matches,
                  'global_ba': 'caspar' if use_gpu else 'ceres'}
