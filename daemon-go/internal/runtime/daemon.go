package runtime

import (
	"context"
	"fmt"
	"math/rand/v2"
	"os"
	"path/filepath"
	"sync"
	"time"
)

type pollResult struct {
	stopped   bool
	err       error
	submitted time.Time
}
type Monitor struct {
	mu             sync.Mutex
	G              *Gateway
	stopped        bool
	reason         string
	observed, next time.Time
	pending        bool
	results        chan pollResult
	close          chan struct{}
	done           chan struct{}
	workers        sync.WaitGroup
}

func NewMonitor(g *Gateway) *Monitor {
	return &Monitor{G: g, stopped: g.C.Settings["initial_propagation_enabled"] != true, observed: g.Now(), results: make(chan pollResult, 1), close: make(chan struct{}), done: make(chan struct{})}
}
func (m *Monitor) Tick() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.G.Now()
	if m.pending {
		select {
		case r := <-m.results:
			if r.err == nil {
				m.stopped = m.stopped || r.stopped
				m.observed = r.submitted
				if r.stopped && m.reason == "" {
					m.reason = "remote stop/hold/cycle fence"
				}
			}
			m.pending = false
		default:
		}
	}
	if now.Sub(m.observed) >= time.Duration(m.G.C.N("control_max_age_seconds"))*time.Second {
		m.stopped = true
		if m.reason == "" {
			m.reason = "control freshness expired"
		}
	}
	if !m.pending && !now.Before(m.next) {
		m.pending = true
		m.next = now.Add(time.Duration(m.G.C.N("control_poll_seconds")) * time.Second)
		m.workers.Add(1)
		go func(submitted time.Time) {
			defer m.workers.Done()
			var stopped bool
			err := protocolError(func() { stopped = m.G.PollStopped() })
			m.results <- pollResult{stopped, err, submitted}
		}(now)
	}
	return m.stopped
}
func (m *Monitor) Start() {
	go func() {
		defer close(m.done)
		ticker := time.NewTicker(250 * time.Millisecond)
		defer ticker.Stop()
		for {
			m.Tick()
			select {
			case <-m.close:
				return
			case <-ticker.C:
			}
		}
	}()
}
func (m *Monitor) Stop()  { m.mu.Lock(); m.stopped = true; m.mu.Unlock() }
func (m *Monitor) Close() { close(m.close); <-m.done; m.workers.Wait() }

type Control interface {
	Tick() bool
	Start()
	Stop()
	Close()
}
type Daemon struct {
	G              *Gateway
	Monitor        Control
	StateDir       string
	lastReady      time.Time
	propagated     bool
	waitStarted    time.Time
	configIdentity string
	cancelled      map[string]bool
}

func NewDaemon(g *Gateway) *Daemon {
	return &Daemon{G: g, Monitor: NewMonitor(g), StateDir: "/var/lib/cloud-glider", configIdentity: digest(g.C.Raw), cancelled: map[string]bool{}}
}
func (d *Daemon) stopFile() string {
	return filepath.Join(d.StateDir, "stop-"+d.G.id()+"-"+d.G.selfPath())
}
func (d *Daemon) StopChildren() {
	if _, e := os.Stat(d.stopFile()); os.IsNotExist(e) {
		temp := d.stopFile() + ".tmp"
		f, e := os.OpenFile(temp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0640)
		if e != nil {
			panic(&Transient{e})
		}
		_, e = f.WriteString(d.G.C.SHA)
		if e == nil {
			e = f.Sync()
		}
		closeErr := f.Close()
		if e == nil {
			e = closeErr
		}
		if e == nil {
			e = os.Rename(temp, d.stopFile())
		}
		if e != nil {
			panic(&Transient{e})
		}
	}
	paths := append([]string{d.G.selfPath()}, d.G.C.Children(d.G.selfPath())...)
	for _, path := range paths {
		if !d.cancelled[path] {
			d.G.StopNode(path)
			d.cancelled[path] = true
		}
	}
}
func (d *Daemon) Cycle() string {
	g := d.G
	c := g.C
	children := c.Children(g.selfPath())
	if d.Monitor.Tick() {
		d.StopChildren()
		return "STOPPED"
	}
	node := g.node(g.selfPath(), "NODE")
	if node["status"] == "RETIRING" {
		g.Retire()
		return "RETIRING"
	}
	c.Validate()
	require(digest(c.Raw) == d.configIdentity, "CONTINUATION_CONFIG_CHANGED", "immutable readiness configuration changed")
	if g.Now().Sub(d.lastReady) >= 5*time.Second {
		if d.Monitor.Tick() {
			d.StopChildren()
			return "STOPPED"
		}
		g.PublishReadiness(g.Now().Unix(), len(children) > 0)
		d.lastReady = g.Now()
	}
	if node["owner"] != g.InstanceID {
		return "CANDIDATE"
	}
	if len(children) == 0 {
		if node["status"] != "LEAF" {
			g.MarkLeaf()
		}
		return "LEAF"
	}
	if c.Settings["binary_fanout_enabled"] != true && !g.SingleLaunchReady() {
		return "WAITING_FOR_PARENT"
	}
	if d.waitStarted.IsZero() {
		d.waitStarted = g.Now()
	}
	timeout := time.Duration(c.N("readiness_timeout_seconds")) * time.Second
	require(d.propagated || g.Now().Sub(d.waitStarted) < timeout, "CONTINUATION_LAUNCH_TIMEOUT", "real continuation not proven; preserve predecessor")
	ids := make([]string, len(children))
	errs := make([]error, len(children))
	var workers sync.WaitGroup
	for i, path := range children {
		if d.Monitor.Tick() {
			workers.Wait()
			d.StopChildren()
			return "STOPPED"
		}
		workers.Add(1)
		go func(i int, path string) {
			defer workers.Done()
			errs[i] = protocolError(func() { ids[i] = g.Launch(c.Spec(path, g.InstanceID, "handoff-"+path)) })
		}(i, path)
	}
	workers.Wait()
	for _, err := range errs {
		if err != nil {
			panic(err)
		}
	}
	if !d.propagated {
		if d.Monitor.Tick() {
			d.StopChildren()
			return "STOPPED"
		}
		g.PublishPropagation(children, ids, g.Now().Unix())
		d.propagated = true
	}
	for i, path := range children {
		if d.Monitor.Tick() {
			d.StopChildren()
			return "STOPPED"
		}
		if !g.Accept(c.Spec(path, g.InstanceID, "handoff-"+path), ids[i], g.Now()) {
			require(g.Now().Sub(d.waitStarted) <= timeout, "CHILD_READINESS_TIMEOUT", "child readiness ambiguous; preserve parent")
			return "WAITING_FOR_CHILD"
		}
	}
	if !g.ParentTerminated() {
		return "WAITING_FOR_PARENT_RETIREMENT"
	}
	if d.Monitor.Tick() {
		d.StopChildren()
		return "STOPPED"
	}
	if !g.AuthorizeRetirement(children, g.Now(), false) {
		require(g.Now().Sub(d.waitStarted) < timeout, "CONTINUATION_LAUNCH_TIMEOUT", "successor continuation not proven")
		return "WAITING_FOR_CONTINUATION"
	}
	g.Retire()
	return "RETIRING"
}
func (d *Daemon) Run(ctx context.Context) int {
	d.Monitor.Start()
	defer d.Monitor.Close()
	g := d.G
	err := protocolError(func() {
		if e := os.MkdirAll(d.StateDir, 0750); e != nil {
			panic(&Transient{e})
		}
		if b, e := os.ReadFile(d.stopFile()); e == nil {
			require(string(b) == g.C.SHA, "LOCAL_STOP_CONFLICT", "persisted stop belongs to another configuration")
			d.Monitor.Stop()
		} else if !os.IsNotExist(e) {
			panic(&Transient{e})
		}
		g.VerifySelf()
		g.Initialize()
		failures := 0
		for {
			select {
			case <-ctx.Done():
				return
			default:
			}
			started := time.Now()
			result := ""
			err := protocolError(func() { result = d.Cycle() })
			delay := time.Duration(g.C.N("readiness_poll_seconds")) * time.Second
			if err == nil {
				g.Emit("phase_timing", M{"phase": "family_cycle", "outcome": result, "duration_seconds": time.Since(started).Seconds()})
				g.Emit("family_cycle", M{"node_path": g.selfPath(), "result": result, "duration_seconds": time.Since(started).Seconds()})
				failures = 0
				if result == "RETIRING" || result == "STOPPED" {
					return
				}
			} else {
				if ctx.Err() != nil {
					return
				}
				if _, ok := err.(*Safety); ok {
					panic(err)
				}
				failures++
				fmt.Fprintln(os.Stderr, err)
				maximum := min(time.Duration(g.C.N("retry_backoff_max_seconds"))*time.Second, delay*time.Duration(int64(1)<<min(failures, 10)))
				delay += time.Duration(rand.Float64() * float64(maximum-delay))
			}
			select {
			case <-ctx.Done():
				return
			case <-time.After(delay):
			}
		}
	})
	if err == nil || ctx.Err() != nil {
		return 0
	}
	fmt.Fprintln(os.Stderr, err)
	if s, ok := err.(*Safety); ok {
		d.Monitor.Stop()
		if e := protocolError(d.StopChildren); e != nil {
			fmt.Fprintln(os.Stderr, e)
		}
		if e := protocolError(func() {
			r := g.call("lambda", "invoke", M{"FunctionName": g.C.S("emergency_hold_function_name"), "InvocationType": "Event", "Payload": M{"generation": g.C.S("generation"), "error_code": s.Code, "correlation_id": randomID(), "request_id": g.id(), "node_path": g.selfPath()}})
			if number(r["StatusCode"]) != 202 || truthy(r["FunctionError"]) {
				retry("emergency hold request not accepted")
			}
		}); e != nil {
			fmt.Fprintln(os.Stderr, e)
		}
		return 2
	}
	return 1
}
