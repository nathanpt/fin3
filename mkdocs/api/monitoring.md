# Monitoring

Resource tracking and live display utilities. Opt-in via `monitor=True` on
`MarketDataFetcher(...)` or `get_data(...)`; disabled by default.

::: fin3.monitoring.ResourceTracker
::: fin3.monitoring.ResourceReport
::: fin3.monitoring.collector.SampledMetrics
::: fin3.monitoring.collector.RSSSampler
::: fin3.monitoring.collector.ByteCounter
::: fin3.monitoring.collector.compute_symbol_sizes
::: fin3.monitoring.collector.compute_library_size
::: fin3.monitoring.render.render_live_panel
::: fin3.monitoring.render.render_summary
::: fin3.monitoring.tmux.is_in_tmux
::: fin3.monitoring.tmux.create_monitor_pane
::: fin3.monitoring.tmux.kill_pane