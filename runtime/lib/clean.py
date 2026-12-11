"""执行清理：只处理用户在审查页勾选、且在本次 review.json 里的项目。删除前逐项复核。"""
import os
import shutil
import time
from pathlib import Path

import plat
from common import HOME, disk_status, du_bytes, is_protected, load_config, load_rules, same_fingerprint, tree_fingerprint

# 这些是用户自己的文件/文件夹：删之前必须确认和扫描时一模一样（文件夹只核对不可重建的）
DIR_KINDS = ("large-dir",)
FILE_KINDS = ("large-file",)


def _rm(path, errors):
    def onerror(func, p, exc):
        errors.append(p)
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, onerror=onerror)
    else:
        try:
            os.remove(path)
        except OSError:
            errors.append(path)


def _to_trash(path):
    return plat.to_trash(path, HOME)


def _changed_since_scan(it, path):
    """用户文件删除前的复核：和扫描时不一致、或者没法确认，都返回跳过原因；确认没变返回 None。"""
    # 只核对删了找不回、也重建不了的文件夹：能重建的缓存类不核对（软件一直在写的缓存，每次都对不上，会永远清不掉）
    if it["kind"] in DIR_KINDS and not it.get("regenerable"):
        if "fingerprint" not in it:
            return "这份扫描结果来自旧版本，没法确认文件夹里有没有改动，为安全起见跳过，请重新扫描"
        if it["fingerprint"] is None:
            return "扫描时没能读完这个文件夹，没法确认里面有没有改动，为安全起见跳过"
        now = tree_fingerprint(path)
        if now is None:
            return "这个文件夹现在读不全（可能没有权限或正在变化），为安全起见跳过，请重新扫描"
        if not same_fingerprint(now, it["fingerprint"]):
            return "扫描之后文件夹里有新改动，为安全起见没有清理。如果是某个软件一直在往里写，先关掉它，再重新扫描"
    elif it["kind"] in FILE_KINDS:
        if not it.get("mtimeAtScan"):
            return "扫描时没能读到修改时间，没法确认有没有改动，为安全起见跳过，请重新扫描"
        try:
            if abs(os.stat(path).st_mtime - it["mtimeAtScan"]) > 2:
                return "扫描之后被修改过，为安全起见跳过，请重新扫描"
        except OSError:
            return "现在读不到这个文件，为安全起见跳过，请重新扫描"
    return None


def clean(review, ids, log=print):
    cfg, rules = load_config(), load_rules()
    by_id = {it["id"]: it for it in review["items"]}
    free_before, _ = disk_status()
    results = []
    for cid in ids:
        it = by_id.get(cid)
        res = {"id": cid, "path": it["path"] if it else None, "status": "skipped", "message": "", "freedBytes": 0}
        results.append(res)
        if not it:
            res["message"] = "不在本次审查清单里"
            continue
        path = it["path"]
        if it.get("defaultTier") == "keep":     # 旧审查清单里的 AI 判断可能覆盖了扫描时的「不清理」
            res["message"] = "扫描时已标为不清理，已跳过"
            continue
        if it.get("tier") == "keep" or is_protected(path, cfg, rules):
            res["message"] = "在保护名单内，已跳过"
            continue
        if not os.path.exists(path):
            res["status"], res["message"] = "gone", "已经不存在"
            continue
        changed = _changed_since_scan(it, path)
        if changed:
            res["message"] = changed
            continue
        before, _ = du_bytes(path)
        errors = []
        trashing = it.get("tier") == "optional" and cfg.get("optionalAction", "trash") == "trash" and it.get("ruleId") != "user-trash"
        try:
            if trashing:
                dest = _to_trash(path)
                res["status"], res["message"] = "trashed", f"已移到废纸篓（{dest.name}），清空废纸篓后才会真正释放空间"
            elif it.get("mode") == "contents":
                for child in os.scandir(path):
                    _rm(child.path, errors)
                res["status"] = "deleted"
            else:
                _rm(path, errors)
                res["status"] = "deleted"
        except Exception as e:      # 单项失败也不能中断整批（#6：AttributeError 曾绕过 except OSError）
            if trashing and not os.path.exists(path):
                # 回收站接口报了错，但东西其实已经移走了（#6 里就是这样）：如实告诉用户在废纸篓，别显示失败让人重复操作
                res["status"], res["message"] = "trashed", "已移到废纸篓，清空废纸篓后才会真正释放空间"
                res["trashedBytes"] = before
                log(f"{res['status']:8s} {path}")
                continue
            res["status"], res["message"] = "failed", f"失败：{getattr(e, 'strerror', None) or e}"
            continue
        after, _ = du_bytes(path) if os.path.exists(path) else (0, False)
        if res["status"] == "trashed":
            res["trashedBytes"] = before          # 在废纸篓里，清空后才释放
        else:
            res["freedBytes"] = max(0, before - after)
        if errors:
            res["status"] = "partial" if res["freedBytes"] else "failed"
            res["message"] = f"有 {len(errors)} 个文件受系统保护或正在使用，未能删除（其余已清理）"
        log(f"{res['status']:8s} {path}")
    free_after, _ = disk_status()
    return {"results": results, "freeBefore": free_before, "freeAfter": free_after,
            "freedBytes": max(0, free_after - free_before), "finishedAt": time.time()}
