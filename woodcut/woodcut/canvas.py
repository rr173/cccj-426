"""有限大小的整点画布。"""


class Canvas:
    def __init__(self, width, height, palette=256):
        if width <= 0 or height <= 0 or palette <= 1:
            raise ValueError("画布尺寸与色域必须为正")
        self.width = int(width)
        self.height = int(height)
        self.palette = int(palette)
        self.rows = [[0] * self.width for _ in range(self.height)]

    def in_bounds(self, x, y):
        return 0 <= x < self.width and 0 <= y < self.height

    def set(self, x, y, color):
        if self.in_bounds(x, y):
            self.rows[y][x] = color % self.palette

    def get(self, x, y):
        if self.in_bounds(x, y):
            return self.rows[y][x]
        return 0

    def add(self, x, y, delta):
        if self.in_bounds(x, y):
            self.rows[y][x] = (self.rows[y][x] + delta) % self.palette

    def fill(self, x0, y0, x1, y1, color):
        lo_x, hi_x = sorted((x0, x1))
        lo_y, hi_y = sorted((y0, y1))
        lo_x = max(lo_x, 0)
        lo_y = max(lo_y, 0)
        hi_x = min(hi_x, self.width - 1)
        hi_y = min(hi_y, self.height - 1)
        c = color % self.palette
        for y in range(lo_y, hi_y + 1):
            row = self.rows[y]
            for x in range(lo_x, hi_x + 1):
                row[x] = c

    def copy(self, sx, sy, dx, dy, w, h):
        """矩形拷贝（先快照再落笔，重叠区域行为确定）。"""
        if w <= 0 or h <= 0:
            return
        snapshot = [[self.get(sx + i, sy + j) for i in range(w)] for j in range(h)]
        for j in range(h):
            for i in range(w):
                self.set(dx + i, dy + j, snapshot[j][i])

    def to_rows(self):
        return [list(r) for r in self.rows]

    @classmethod
    def from_rows(cls, rows, palette=256):
        height = len(rows)
        width = len(rows[0]) if height else 0
        c = cls(width, height, palette)
        c.rows = [list(map(int, r)) for r in rows]
        return c

    def render_ascii(self):
        shades = " .:-=+*#%@"
        top = len(shades) - 1
        out = []
        for row in self.rows:
            out.append("".join(shades[(v * top) // (self.palette - 1)] for v in row))
        return "\n".join(out)
