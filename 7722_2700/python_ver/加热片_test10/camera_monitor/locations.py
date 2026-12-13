"""Physical display rectangles, expressed as fractions of the original camera frame."""


def region(panel):
    return dict(camera=panel['camera'], box=list(panel['box']))


def same_location(left, right):
    if not left or not right or left['camera'] != right['camera']:
        return False
    a, b = left['box'], right['box']
    overlap = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    return overlap > .5 * max((a[2]-a[0])*(a[3]-a[1]), (b[2]-b[0])*(b[3]-b[1]))


def describe(location):
    x1, y1, x2, y2 = location['box']
    x, y = (x1+x2)/2, (y1+y2)/2
    vertical = '上' if y < .45 else '下' if y > .55 else '中'
    return f'{vertical}部（横 {x:.0%}，纵 {y:.0%}）'
