"""Sample the frame buffers offline. No window creation or desktop capture."""

import pytest

from avrora_automation.busy_border import edges, SuccessGlow
from avrora_automation.glow import DEPTH, Ribbon


@pytest.mark.parametrize("mode,period", [("running", 13), ("recovering", 16),
                                          ("attention", 14), ("success", 12)])
def test_ribbon_cycles_with_a_soft_transparent_inside_edge(mode, period):
    width, height = 512, 288
    ribbon = Ribbon(width, height, mode)
    frames = ribbon.frame(0)
    assert frames != ribbon.frame(.2) and frames == ribbon.frame(period)
    for pixels, (_, _, w, h) in zip(frames, edges((0, 0, width, height))):
        assert len(pixels) == 4*w*h
        assert all(max(b, g, r) <= a for b, g, r, a in
                   zip(pixels[::4], pixels[1::4], pixels[2::4], pixels[3::4]))
    top, bottom, left, right = frames
    assert left[3] == right[4*DEPTH-1] == top[4*DEPTH+3] == bottom[-4*DEPTH-1] == 255
    for band, outer_y, step in ((top, 0, 1), (bottom, DEPTH - 1, -1)):
        edge = outer_y * width * 4
        assert min(band[edge+3:edge+4*width:4]) == 255
        for x, direction in ((0, 1), (width - 1, -1)):
            indices = [4*((outer_y + step*i)*width + x + direction*i) for i in range(DEPTH)]
            diagonal = [band[j+3] for j in indices]
            assert diagonal[:22] == [255] * 22
            assert diagonal == sorted(diagonal, reverse=True) and diagonal[-1] == 0
            # The entire filled corner brightens towards the arc, even near the tip.
            brightness = [sum(band[j:j+3]) for j in indices[:22]]
            assert brightness == sorted(brightness)
            assert brightness[0] == pytest.approx(.66 * brightness[-1], abs=3)
            assert brightness[0] < brightness[4] < brightness[10] < brightness[17] < brightness[-1]
    assert left[4*DEPTH-1] == right[3] == 0
    x = width // 2
    alpha = list(top[4*x+3::4*width])
    assert alpha == sorted(alpha, reverse=True)
    assert alpha[0] == 255 and 220 < alpha[1] < 255 and 195 < alpha[2] < 255 and alpha[-1] == 0
    # Sample the moving wash ten pixels inward from the brightest line.
    y = 10
    assert len(set(top[4*(y*width+DEPTH)+3:4*((y+1)*width-DEPTH):4])) > 5


def test_running_highlights_travel_through_the_rounded_corners():
    width, height = 1920, 1080
    ribbon = Ribbon(width, height, "running")
    top, bottom, left, right = ribbon.frame(0)
    # The outer edge moves right, including bright white and sky-blue peaks.
    moved = ribbon.frame(13 * 120 / ribbon.length)[0]
    assert top[4*DEPTH:4*(width-DEPTH-120)] == moved[4*(DEPTH+120):4*(width-DEPTH)]
    edge = top[4*DEPTH:4*(width-DEPTH)]
    assert min(edge[::4]) == 255 and min(edge[1::4]) >= 170
    assert min(edge[2::4]) < 30 and max(edge[2::4]) > 245
    glow = top[4*(width*34+DEPTH)+3:4*(width*35-DEPTH):4]
    assert min(glow) > 0 and max(glow) - min(glow) > 20
    # Compare pixels at the four horizontal/vertical window boundaries.
    for band, y, offset in ((top, DEPTH-1, 0), (bottom, 0, height-2*DEPTH-1)):
        for side, x in ((left, 0), (right, width-DEPTH)):
            a = band[4*(y*width+x):4*(y*width+x+DEPTH)]
            b = side[4*offset*DEPTH:4*(offset+1)*DEPTH]
            assert max(abs(i-j) for i, j in zip(a, b)) <= 6


def test_success_waits_for_movement_and_fades_even_if_mouse_returns():
    glow = SuccessGlow((-130, 50))
    assert glow.alpha((-130, 50), 3600) == 255
    assert glow.alpha((-128, 48), 3601) == 255
    assert glow.alpha((-119, 50), 3602) == 255
    assert glow.alpha((-118, 50), 3603) == 255
    assert 0 < glow.alpha((-130, 50), 3603.2) < 255
    assert glow.alpha((-130, 50), 3603.4) == 0
