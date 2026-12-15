// SongRecPi case: Waveshare 4.3" DSI LCD + CM4 on a Waveshare CM4-IO-BASE-A.
// Two parts, both print flat without supports:
//   front: the shell. The screen drops in from the back against a lip; prints face down.
//   lid:   the back. The base board screws onto its standoffs; 4 screws hold it to the front.
// Render one:  openscad -D 'part="front"' -o front.stl songrecpi-case.scad   (or "lid", "both")
//
// MEASURE BEFORE PRINTING: the defaults are from the published specs, not calipers. The ones
// to check are marked (*). Screws: 4x M2.5 x 8 (lid), 4x M2.5 x 5 (board), self-tapping into
// the plastic, or heat-set inserts (then set boss_hole = insert's hole size).

part = "both";                 // "front", "lid" or "both" (side by side, for a preview)

// ── Screen (Waveshare 4.3inch DSI LCD) ───────────────────────────────────────────────────
scr_w = 105.5;                 // (*) outline width
scr_h = 67.2;                  // (*) outline height
scr_t = 6.0;                   // (*) thickness at the edges (glass + panel), not its back parts
scr_back = 5.0;                // (*) how far its back PCB/connector sticks out behind that
lip = 3.0;                     // how far the front overlaps the glass edge (the border is black)

// ── Base board (CM4-IO-BASE-A, with the CM4 on it) ───────────────────────────────────────
b_w = 85;                      // (*) board size
b_h = 56;
b_holes = [[3.5, 3.5], [61.5, 3.5], [3.5, 52.5], [61.5, 52.5]];  // (*) hole centers from a corner
b_off = [0, 0];                // shift the board from centered, if a port needs to reach a wall
b_parts = 16;                  // (*) tallest part on the board (Ethernet jack / USB-A) above it
standoff = 4;                  // board's gap above the lid

// ── Openings for the ports (whole board edge, at board level), on these walls ────────────
ports_bottom = true;           // long edge, bottom when standing
ports_left = true;             // short edge, left as you face the screen
ports_right = false;
port_margin = 1.0;             // extra room around the board edge's height band

// ── Walls ────────────────────────────────────────────────────────────────────────────────
wall = 2.0;
front_t = 1.6;                 // front face thickness
lid_t = 2.0;
clr = 0.4;                     // fit clearance around the screen
boss = 7;                      // corner screw bosses (square)
boss_hole = 2.2;               // pilot for M2.5 self-tapping
lid_hole = 2.8;                // clearance for M2.5 in the lid
corner_r = 3;
vent = true;

$fn = 40;

in_w = scr_w + 2 * clr;
in_h = scr_h + 2 * clr;
out_w = in_w + 2 * wall;
out_h = in_h + 2 * wall;
// Behind the screen: its back parts or the board's parts, whichever needs more, + the board.
behind = max(scr_back, 1) + 2 + b_parts + 1.6 + standoff;
depth = front_t + scr_t + behind;            // front face to the lid's inside
board_z = depth - standoff - 1.6;            // board's top face, from the front face
boss_pos = [[wall + boss / 2, wall + boss / 2], [out_w - wall - boss / 2, wall + boss / 2],
            [wall + boss / 2, out_h - wall - boss / 2], [out_w - wall - boss / 2, out_h - wall - boss / 2]];

module rounded(w, h, t, r = corner_r) {
    linear_extrude(t) offset(r) offset(-r) square([w, h]);
}

module front() {
    difference() {
        union() {
            difference() {
                rounded(out_w, out_h, depth);
                translate([wall, wall, front_t]) cube([in_w, in_h, depth]);             // the inside
                translate([wall + lip, wall + lip, -1]) cube([in_w - 2 * lip, in_h - 2 * lip, front_t + 2]);  // window
            }
            // Corner bosses, from just behind the screen to the lid: they also hold the screen in.
            for (p = boss_pos) translate([p[0] - boss / 2, p[1] - boss / 2, front_t + scr_t + clr])
                cube([boss, boss, depth - front_t - scr_t - clr]);
        }
        for (p = boss_pos) translate([p[0], p[1], front_t + scr_t + 2]) cylinder(d = boss_hole, h = depth);
        // Port openings: the band from the board's underside to the top of its parts.
        z0 = board_z - b_parts - port_margin;
        z1 = board_z + 1.6 + port_margin;
        bx = (out_w - b_w) / 2 + b_off[0];
        by = (out_h - b_h) / 2 + b_off[1];
        if (ports_bottom) translate([bx, -1, z0]) cube([b_w, wall + 2, z1 - z0 + 1]);
        if (ports_left) translate([-1, by, z0]) cube([wall + 2, b_h, z1 - z0 + 1]);
        if (ports_right) translate([out_w - wall - 1, by, z0]) cube([wall + 2, b_h, z1 - z0 + 1]);
    }
}

module lid() {
    bx = (out_w - b_w) / 2 + b_off[0];
    by = (out_h - b_h) / 2 + b_off[1];
    difference() {
        union() {
            rounded(out_w, out_h, lid_t);
            for (h = b_holes) translate([bx + h[0], by + h[1], 0]) cylinder(d = 6, h = lid_t + standoff);
        }
        for (p = boss_pos) translate([p[0], p[1], -1]) {
            cylinder(d = lid_hole, h = lid_t + 2);
            cylinder(d1 = 5.5, d2 = lid_hole, h = 1.4);                 // countersink, outside
        }
        for (h = b_holes) translate([bx + h[0], by + h[1], 0.6]) cylinder(d = boss_hole, h = lid_t + standoff);
        if (vent) for (i = [0 : 6]) translate([out_w / 2 - 20, out_h / 2 - 19.25 + i * 6, -1])
            rounded(40, 2.5, lid_t + 2, 1.2);                          // between the standoffs
    }
}

if (part == "front") front();
else if (part == "lid") lid();
else { front(); translate([out_w + 10, 0, 0]) lid(); }

echo(str("Case outside: ", out_w, " x ", out_h, " x ", depth + lid_t, " mm"));
