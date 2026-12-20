import campus_uu_session as session

def test_session_monitor_protects_service_only_and_closing():
    m=session.SessionMonitor(clock=lambda: 0)
    base=session.Sample((1,2),0,1,0,1,True,(('a',1,1),('b',1,1),('c',1,1),('d',1,1)))
    assert m.observe(base) is None
    assert "服务端后台" in m.detail
    closing=session.Sample(base.identity,0,1,0,1,True,base.logs,closing=(("x","y","z"),))
    assert m.observe(closing) is None
    assert "服务端后台" in m.detail

def test_session_monitor_requires_quiet_window():
    now=[0]
    m=session.SessionMonitor(clock=lambda:now[0])
    base=session.Sample((1,2),0,0,0,0,True,(('a',1,1),('b',1,1),('c',1,1),('d',1,1)))
    assert m.observe(base) is False
    now[0]=60
    assert m.observe(base) is False
    now[0]=120
    assert m.observe(base) is False
    assert m.ready()

def test_session_monitor_logs_activity_blocks_recovery():
    now=[0]
    m=session.SessionMonitor(clock=lambda:now[0])
    a=session.Sample((1,2),0,0,0,0,True,(('a',1,1),('b',1,1),('c',1,1),('d',1,1)))
    b=session.Sample((1,2),0,0,0,0,True,(('a',2,2),('b',1,1),('c',1,1),('d',1,1)))
    assert m.observe(a) is False
    now[0]=180
    assert m.observe(b) is False
    assert "持续复核" in m.detail
