# one worker that can serve several people at the same time
# the cache and support queue live in memory, so there must be exactly one worker
workers = 1
worker_class = 'gthread'
threads = 16  # spare hands, so slow outside calls do not queue everyone else
timeout = 120
keepalive = 30
