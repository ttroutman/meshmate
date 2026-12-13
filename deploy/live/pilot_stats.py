"""Read cached local counters on the daemon loop for the authenticated edge service."""

import math
import cherrypy
from .pilot_auth import require_pilot
from .pilot_events import ack_counts


async def aggregate(daemon):
    engine = daemon.repeater_handler
    counters = {
        name: getattr(engine, name, None)
        for name in (
            "rx_count",
            "forwarded_count",
            "dropped_count",
            "recv_flood_count",
            "recv_direct_count",
            "sent_flood_count",
            "sent_direct_count",
            "flood_dup_count",
            "direct_dup_count",
            "uptime_seconds",
        )
    }
    counters["noise_floor_dbm"] = engine.get_cached_noise_floor()
    counters["router_queue_depth"] = daemon.router.queue.qsize()
    counters.update(ack_counts())
    airtime = engine.airtime_budgets.node_stats()
    for name in ("total_airtime_ms", "total_rx_airtime_ms"):
        counters[name] = airtime.get(name)
    result = {k: v for k, v in counters.items() if type(v) in (int, float) and math.isfinite(v)}
    timings = getattr(engine, "forward_latency", None)
    if timings is not None:
        snapshot = timings.snapshot()
        result.update(forward_latency_count=snapshot["count"],
                      forward_latency_sum_us=snapshot["sum_us"],
                      forward_latency_histogram=snapshot)
    return result


@cherrypy.expose
@cherrypy.tools.json_out()
@require_pilot
def pilot_stats(self):
    return self._run_async(aggregate(self.daemon_instance))
