# one worker that can serve several people at the same time
# the cache and support queue live in memory, so there must be exactly one worker
workers = 1
worker_class = 'gthread'
threads = 8
timeout = 120
keepalive = 30
