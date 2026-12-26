# Case variants: USB-C closer to the outside

The USB-C port sits far inside the case because the base board is centered: its long edge is 6 mm inside the bottom wall and its short edge 10.6 mm inside the left wall, plus the 2 mm wall. These variants move the board against the wall its USB-C faces, so a plug only has to reach about 2.5 mm in. The opening on that wall also gets a 1.5 mm 45° bevel on the outside, so the plug's body can sit right against the case.

The screen goes in from the back, so that side can't simply be angled inward: the screen wouldn't fit past it. Moving the board gets the same result without changing the outside.

Check which edge the USB-C is on first, then print that variant's front and lid together, because the board's standoffs move with it.

| Variant | Files | What changes |
|---|---|---|
| USB-C on the **bottom** (long) edge | `songrecpi-case-front-usbc-bottom.stl`, `songrecpi-case-lid-usbc-bottom.stl` | Board against the bottom wall, 0.5 mm gap. Nothing else moves. |
| USB-C on the **left** (short) edge | `songrecpi-case-front-usbc-left.stl`, `songrecpi-case-lid-usbc-left.stl` | Board against the left wall. The two left corner posts get thinner (5 mm instead of 7) so the board fits between them. The bottom opening stops short of the corner screw, so any bottom-edge port within about 7 mm of the board's left end is covered. |

![Both fronts](preview.png)

The originals (`../songrecpi-case-front.stl`, `../songrecpi-case-lid.stl`) are unchanged.

To make them yourself or tweak them:

```
openscad -D 'part="front"' -D 'port_wall="bottom"' -o front.stl ../songrecpi-case.scad
openscad -D 'part="lid"'   -D 'port_wall="bottom"' -o lid.stl   ../songrecpi-case.scad
```

`port_gap` sets the space between the board and the wall, `port_chamfer` the bevel (0 for none), and `post_thin` the left posts' size.
