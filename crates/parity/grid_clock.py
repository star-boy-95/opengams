"""Record when completion first becomes visible to an asynchronous model.

Only the event order goes to the other engine. A signal names the handle
that woke a wait, or distinguishes a running job from a finished one on a
poll. The solver's status, result and success or failure never go with it.
"""


def record(grid, readings):
    visible = set()
    status, ready, resubmit = grid.status, grid.ready, grid.resubmit

    def poll(handle, done):
        if handle not in visible:
            readings.append([f"grid.poll.{int(handle)}", int(done)])
            if done:
                visible.add(handle)

    def measured_status(handle):
        answer = status(handle)
        if answer:
            poll(handle, answer != 1)
        return answer

    def measured_ready(handles, seconds):
        answer = ready(handles, seconds)
        if answer in (0, 4, 5) and visible.isdisjoint(handles):
            # Completion is monotone until a resubmission. If several
            # jobs are ready, any one can account for the wake-up.
            wake = 0
            if answer == 0:
                wake = next(h for h in handles if h in grid.jobs and grid.jobs[h].done)
                visible.add(wake)
            readings.append(["grid.wait", wake])
        return answer

    def measured_resubmit(handle):
        answer = resubmit(handle)
        if answer in (0, 3):
            poll(handle, answer == 0)
        if answer == 0:
            visible.discard(handle)
        return answer

    grid.status = measured_status
    grid.ready = measured_ready
    grid.resubmit = measured_resubmit
