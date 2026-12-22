"""Place project islands once, using dependency-weighted static interpolation."""

from collections import defaultdict
from math import cos, hypot, log1p, pi, sin


def _activation(ids, adjacency):
    """Evolve the Gierer–Meinhardt fields over weighted project dependencies."""
    activator = {key: 1 + .012 * log1p(len(adjacency[key])) for key in ids}
    inhibitor = dict.fromkeys(ids, .85)
    for _ in range(24):
        next_a, next_h = {}, {}
        for key in ids:
            a, h = activator[key], inhibitor[key]
            links = adjacency[key]
            weight = sum(amount for _, amount in links) or 1
            da = sum(amount * (activator[other] - a) for other, amount in links) / weight
            dh = sum(amount * (inhibitor[other] - h) for other, amount in links) / weight
            next_a[key] = a + .08 * (.02 + .08 * a * a / (h + .15) - .1 * a + .012 * da)
            next_h[key] = h + .08 * (.02 + .08 * a * a - .12 * h + 1.5 * dh)
        activator, inhibitor = next_a, next_h
    return activator


def _ring_centers(projects):
    """Seed the largest project in the middle and place others on padded rings."""
    first, *remaining = projects
    centers = {first[0]: (0, 0)}
    occupied_radius = hypot(first[3], first[4]) / 2
    ring, offset = 1, 0
    while offset < len(remaining):
        batch = remaining[offset:offset + 6 * ring]
        extent = max(hypot(row[3], row[4]) / 2 for row in batch)
        radius = occupied_radius + extent + 5
        if len(batch) > 1:
            radius = max(radius, (extent + 2.5) / sin(pi / len(batch)))
        for index, (key, *_geometry) in enumerate(batch):
            angle = 2 * pi * index / len(batch) - pi / 2
            centers[key] = (radius * cos(angle), radius * sin(angle))
        occupied_radius = radius + extent
        offset += len(batch)
        ring += 1
    return centers


def project_offsets(projects, links):
    """Interpolate toward linked islands within the rings' collision clearance."""
    if not projects:
        return []
    centers = _ring_centers(projects)
    adjacency = defaultdict(list)
    for source, target, weight in links:
        amount = log1p(weight)
        adjacency[source].append((target, amount))
        adjacency[target].append((source, amount))
    activation = _activation(centers, adjacency)
    offsets = []
    for key, left, top, width, height in projects:
        x, y = centers[key]
        neighbors = adjacency[key]
        if neighbors:
            weighted = [(centers[other], weight * activation[other]) for other, weight in neighbors]
            weight = sum(amount for _, amount in weighted)
            dx = sum((other[0] - x) * amount for other, amount in weighted) / weight
            dy = sum((other[1] - y) * amount for other, amount in weighted) / weight
            fraction = min(.22, 1.9 / max(hypot(dx, dy), 1))
            x, y = x + dx * fraction, y + dy * fraction
        offsets.append((key, x - width / 2 - left, y - height / 2 - top))
    return offsets
