"""Display measured transfer progress without counting a resumed prefix as traffic."""
import time


def size_text(count):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if count < 1024 or unit == "GiB":
            return f"{count:.1f} {unit}"
        count /= 1024


class TransferProgress:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.label = None
        self.started = self.baseline = self.previous = 0

    def format(self, label, done, total):
        now = self.clock()
        if label != self.label or done < self.previous:
            self.label, self.started, self.baseline = label, now, done
        self.previous = done
        elapsed = now - self.started
        transferred = done - self.baseline
        display = label if len(label) <= 45 else label[:42] + "…"
        parts = [display, f"{size_text(done)} / {size_text(total)}" if total else f"已读取 {size_text(done)}"]
        if elapsed >= .25 and transferred > 0:
            speed = transferred / elapsed
            parts.append(f"{size_text(speed)}/s")
            if total > done:
                seconds = max(1, round((total - done) / speed))
                remaining = f"{seconds // 60}分{seconds % 60:02d}秒" if seconds >= 60 else f"{seconds}秒"
                parts.append("当前文件约剩 " + remaining)
        return "  ·  ".join(parts)
