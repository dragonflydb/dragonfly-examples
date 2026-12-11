// Multi-goroutine Asynq (Go) benchmark driver for the Datastore Card.
// Writes a memtier-compatible JSON report (plus framework_stats) to --json-out-file.
package main

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/hibiken/asynq"
)

const (
	phaseInit    int32 = 0
	phaseWarmup  int32 = 1
	phaseMeasure int32 = 2
	phaseStop    int32 = 3
	taskType           = "bench:noop"
)

type config struct {
	Host         string
	Port         int
	Mode         string
	Queues       int
	Threads      int
	Producers    int
	Consumers    int
	Concurrency  int
	Pipeline     int
	Duration     int
	Warmup       int
	Jobs         int
	PayloadBytes int
	MaxInFlight  int
	PrefillOnly  bool
	NoPrefill    bool
	JSONOutFile  string
}

type secondBucket struct {
	Count uint64
	MaxMs float64
}

type hist struct {
	mu      sync.Mutex
	buckets [2600]uint64
	count   uint64
	sumMs   float64
	maxMs   float64
	seconds map[int]*secondBucket
}

func newHist() *hist {
	return &hist{seconds: make(map[int]*secondBucket)}
}

func (h *hist) record(ms float64, sec int) {
	if ms < 0 {
		ms = 0
	}
	ns := ms * 1e6
	b := int(math.Ceil(math.Log1p(ns) / math.Log1p(0.01)))
	if b >= len(h.buckets) {
		b = len(h.buckets) - 1
	}
	h.mu.Lock()
	h.buckets[b]++
	h.count++
	h.sumMs += ms
	if ms > h.maxMs {
		h.maxMs = ms
	}
	if sec >= 0 {
		sb := h.seconds[sec]
		if sb == nil {
			sb = &secondBucket{}
			h.seconds[sec] = sb
		}
		sb.Count++
		if ms > sb.MaxMs {
			sb.MaxMs = ms
		}
	}
	h.mu.Unlock()
}

func (h *hist) percentile(q float64) float64 {
	if h.count == 0 {
		return 0
	}
	target := uint64(math.Ceil(float64(h.count) * q))
	var seen uint64
	for i, n := range h.buckets {
		seen += n
		if seen >= target && n > 0 {
			return math.Min(math.Expm1(float64(i)*math.Log1p(0.01))/1e6, h.maxMs)
		}
	}
	return h.maxMs
}

func (h *hist) summary() map[string]any {
	avg := 0.0
	if h.count > 0 {
		avg = h.sumMs / float64(h.count)
	}
	return map[string]any{
		"count": h.count,
		"avg":   avg,
		"p50":   h.percentile(0.5),
		"p99":   h.percentile(0.99),
		"p999":  h.percentile(0.999),
		"max":   h.maxMs,
	}
}

func makePayload(enqNs int64, payloadBytes int) []byte {
	sz := payloadBytes
	if sz < 16 {
		sz = 16
	}
	b := make([]byte, sz)
	binary.BigEndian.PutUint64(b[0:8], uint64(enqNs))
	for i := 8; i < sz; i++ {
		b[i] = 'x'
	}
	return b
}

type taskObserver struct {
	cfg            config
	origin         time.Time
	phase          *atomic.Int32
	measureStartNs *atomic.Int64
	handled        *atomic.Int64
	inFlight       []atomic.Int64
	waitHist       *hist
	handlerHist    *hist
}

func (o *taskObserver) handle(_ context.Context, t *asynq.Task) error {
	pickupNs := time.Since(o.origin).Nanoseconds()
	p := t.Payload()
	var enqNs int64
	var qIdx int
	if len(p) >= 16 {
		enqNs = int64(binary.BigEndian.Uint64(p[0:8]))
		qIdx = int(binary.BigEndian.Uint64(p[8:16]))
	}
	if o.cfg.Mode != "drain" && qIdx >= 0 && qIdx < len(o.inFlight) {
		o.inFlight[qIdx].Add(-1)
	}
	if o.phase.Load() != phaseMeasure {
		return nil
	}
	doneNs := time.Since(o.origin).Nanoseconds()
	handlerMs := math.Max(0, float64(doneNs-pickupNs)/1e6)
	sec := int((pickupNs - o.measureStartNs.Load()) / 1e9)
	if sec < 0 {
		sec = 0
	}
	if o.cfg.Mode == "drain" {
		o.handlerHist.record(handlerMs, sec)
	} else {
		o.handlerHist.record(handlerMs, -1)
		waitMs := math.Max(0, float64(pickupNs-enqNs)/1e6)
		o.waitHist.record(waitMs, sec)
	}
	cur := o.handled.Add(1)
	if o.cfg.Mode == "drain" && int(cur) >= o.cfg.Jobs {
		o.phase.Store(phaseStop)
	}
	return nil
}

func frameworkReport(cfg config, elapsedSec, effectiveTime float64, handled, enqueued, errs int64,
	enqHist, waitHist *hist) map[string]any {
	isDrain := cfg.Mode == "drain"
	producers := cfg.Producers
	var targetReached, pickupLatency, latencyMetric, datastoreLatency any
	if isDrain {
		producers = 0
		targetReached = int(handled) >= cfg.Jobs
	} else {
		pickupLatency = waitHist.summary()
		latencyMetric = "enqueue_to_handler_pickup"
		datastoreLatency = enqHist.summary()
	}
	return map[string]any{
		"framework":                         "asynq",
		"go_version":                        runtime.Version(),
		"mode":                              cfg.Mode,
		"status_scope":                      "benchmark_run",
		"queues":                            cfg.Queues,
		"producers":                         producers,
		"consumers":                         cfg.Consumers,
		"concurrency":                       cfg.Concurrency,
		"payload_bytes":                     cfg.PayloadBytes,
		"elapsed_seconds":                   math.Round(elapsedSec*1000) / 1000,
		"enqueued_count":                    enqueued,
		"enqueue_ops_per_sec":               float64(enqueued) / effectiveTime,
		"throughput_metric":                 "handler_invocations",
		"handler_invocations":               handled,
		"handler_invocations_per_sec":       float64(handled) / effectiveTime,
		"handler_target_reached":            targetReached,
		"acknowledged_completions_observed": false,
		"completed_count":                   nil,
		"completed_ops_per_sec":             nil,
		"drain_complete":                    nil,
		"drain_latency_available":           !isDrain,
		"errors":                            errs,
		"latency_metric":                    latencyMetric,
		"enqueue_latency_ms":                enqHist.summary(),
		"datastore_latency_ms":              datastoreLatency,
		"queue_wait_latency_ms":             nil,
		"handler_pickup_latency_ms":         pickupLatency,
		"e2e_latency_ms":                    nil,
		"process_latency_ms":                nil,
	}
}

func runPrefill(cfg config) {
	addr := fmt.Sprintf("%s:%d", cfg.Host, cfg.Port)
	workers := cfg.Producers
	if workers < 1 {
		workers = 4
	}
	client := asynq.NewClient(asynq.RedisClientOpt{
		Addr:     addr,
		PoolSize: workers * 2,
	})
	defer client.Close()

	t0 := time.Now()
	base := cfg.Jobs / workers
	rem := cfg.Jobs % workers
	var added atomic.Int64
	var errs atomic.Int64
	var wg sync.WaitGroup
	payload := makePayload(0, cfg.PayloadBytes)

	for i := 0; i < workers; i++ {
		count := base
		if i < rem {
			count++
		}
		if count == 0 {
			continue
		}
		wg.Add(1)
		go func(idx, n int) {
			defer wg.Done()
			q := idx % cfg.Queues
			for k := 0; k < n; k++ {
				task := asynq.NewTask(taskType, payload)
				_, err := client.Enqueue(task, asynq.Queue(fmt.Sprintf("q%d", q)),
					asynq.MaxRetry(0))
				if err != nil {
					errs.Add(1)
					fmt.Fprintf(os.Stderr, "prefill worker %d error: %v\n", idx, err)
					return
				}
				added.Add(1)
				q = (q + 1) % cfg.Queues
			}
		}(i, count)
	}
	wg.Wait()
	sec := math.Max(0.001, time.Since(t0).Seconds())
	ok := errs.Load() == 0 && int(added.Load()) == cfg.Jobs
	status := "PREFILL_COMPLETE"
	if !ok {
		status = "FAILED"
	}
	out, _ := json.Marshal(map[string]any{
		"status":              status,
		"prefilled_jobs":      added.Load(),
		"target_jobs":         cfg.Jobs,
		"elapsed_seconds":     math.Round(sec*1000) / 1000,
		"enqueue_ops_per_sec": math.Round(float64(added.Load()) / sec),
		"errors":              errs.Load(),
	})
	fmt.Println(string(out))
	if !ok {
		os.Exit(1)
	}
}

func main() {
	cfg := config{}
	flag.StringVar(&cfg.Host, "host", "127.0.0.1", "server host")
	flag.IntVar(&cfg.Port, "port", 6379, "server port")
	flag.StringVar(&cfg.Mode, "mode", "steady", "steady or drain")
	flag.IntVar(&cfg.Queues, "queues", 1, "number of queues")
	flag.IntVar(&cfg.Threads, "t", 4, "total threads (GOMAXPROCS)")
	flag.IntVar(&cfg.Threads, "threads", 4, "total threads (GOMAXPROCS)")
	flag.IntVar(&cfg.Producers, "producers", 0, "producer goroutine groups")
	flag.IntVar(&cfg.Consumers, "consumers", 0, "consumer servers")
	flag.IntVar(&cfg.Concurrency, "c", 16, "concurrency per consumer/producer")
	flag.IntVar(&cfg.Concurrency, "concurrency", 16, "concurrency per consumer/producer")
	flag.IntVar(&cfg.Pipeline, "pipeline", 1, "must be 1")
	flag.IntVar(&cfg.Duration, "duration", 30, "measurement seconds")
	flag.IntVar(&cfg.Warmup, "warmup", 3, "warmup seconds")
	flag.IntVar(&cfg.Jobs, "jobs", 200_000, "jobs for drain mode")
	flag.IntVar(&cfg.PayloadBytes, "payload-bytes", 256, "task payload size in bytes")
	flag.IntVar(&cfg.MaxInFlight, "max-in-flight", 0, "steady-state in-flight cap per queue")
	flag.BoolVar(&cfg.PrefillOnly, "prefill-only", false, "prefill drain backlog and exit")
	flag.BoolVar(&cfg.NoPrefill, "no-prefill", false, "skip prefill in drain mode")
	flag.StringVar(&cfg.JSONOutFile, "json-out-file", "", "memtier-compatible JSON output path")
	flag.Parse()

	if cfg.Mode != "steady" && cfg.Mode != "drain" {
		fmt.Fprintf(os.Stderr, "invalid --mode %q\n", cfg.Mode)
		os.Exit(2)
	}
	if cfg.Pipeline != 1 {
		fmt.Fprintln(os.Stderr, "--pipeline must be 1 for Asynq")
		os.Exit(2)
	}
	if cfg.PrefillOnly && cfg.NoPrefill {
		fmt.Fprintln(os.Stderr, "cannot set both --prefill-only and --no-prefill")
		os.Exit(2)
	}
	runtime.GOMAXPROCS(cfg.Threads)

	if cfg.Mode == "drain" {
		if cfg.Producers == 0 {
			cfg.Producers = max(1, min(cfg.Queues, cfg.Threads))
		}
		if cfg.Consumers == 0 {
			cfg.Consumers = max(1, cfg.Threads)
		}
	} else if cfg.Producers == 0 && cfg.Consumers == 0 {
		cfg.Producers = max(1, cfg.Threads/2)
		cfg.Consumers = max(1, cfg.Threads-cfg.Producers)
	} else {
		cfg.Producers = max(1, cfg.Producers)
		cfg.Consumers = max(1, cfg.Consumers)
	}

	if cfg.PrefillOnly {
		runPrefill(cfg)
		return
	}
	if cfg.Mode == "drain" && !cfg.NoPrefill {
		runPrefill(cfg)
	}

	addr := fmt.Sprintf("%s:%d", cfg.Host, cfg.Port)
	origin := time.Now()
	var phase atomic.Int32
	var measureStartNs atomic.Int64
	var handled atomic.Int64
	var enqueued atomic.Int64
	var errs atomic.Int64
	inFlight := make([]atomic.Int64, cfg.Queues)

	enqHist := newHist()
	waitHist := newHist()
	procHist := newHist()

	consumersPerQ := max(1, (cfg.Consumers+cfg.Queues-1)/cfg.Queues)
	maxInFlight := int64(cfg.MaxInFlight)
	if maxInFlight <= 0 {
		maxInFlight = int64(max(cfg.Concurrency*2*consumersPerQ, 64))
	}

	servers := make([]*asynq.Server, cfg.Consumers)
	for i := 0; i < cfg.Consumers; i++ {
		qMap := make(map[string]int)
		if cfg.Consumers >= cfg.Queues {
			qMap[fmt.Sprintf("q%d", i%cfg.Queues)] = 1
		} else {
			for q := i; q < cfg.Queues; q += cfg.Consumers {
				qMap[fmt.Sprintf("q%d", q)] = 1
			}
		}
		srv := asynq.NewServer(
			asynq.RedisClientOpt{Addr: addr, PoolSize: cfg.Concurrency + 4},
			asynq.Config{
				Concurrency:     cfg.Concurrency,
				Queues:          qMap,
				LogLevel:        asynq.ErrorLevel,
				ShutdownTimeout: 5 * time.Second,
				ErrorHandler: asynq.ErrorHandlerFunc(func(_ context.Context, _ *asynq.Task, err error) {
					if phase.Load() != phaseStop {
						errs.Add(1)
						fmt.Fprintf(os.Stderr, "asynq handler error: %v\n", err)
					}
				}),
			},
		)
		servers[i] = srv
	}

	mux := asynq.NewServeMux()
	observer := taskObserver{
		cfg: cfg, origin: origin, phase: &phase, measureStartNs: &measureStartNs,
		handled: &handled, inFlight: inFlight, waitHist: waitHist, handlerHist: procHist,
	}
	mux.HandleFunc(taskType, observer.handle)

	startServers := func() {
		for idx, srv := range servers {
			if err := srv.Start(mux); err != nil {
				fmt.Fprintf(os.Stderr, "asynq server %d start error: %v\n", idx, err)
				os.Exit(1)
			}
		}
	}

	var elapsedSec float64
	if cfg.Mode == "drain" {
		measureStartNs.Store(time.Since(origin).Nanoseconds())
		phase.Store(phaseMeasure)
		startServers()
		deadline := time.Now().Add(time.Duration(cfg.Duration) * time.Second)
		for phase.Load() == phaseMeasure && time.Now().Before(deadline) {
			time.Sleep(25 * time.Millisecond)
		}
		phase.Store(phaseStop)
		elapsedSec = math.Max(0.001, float64(time.Since(origin).Nanoseconds()-measureStartNs.Load())/1e9)
	} else {
		phase.Store(phaseWarmup)
		startServers()

		client := asynq.NewClient(asynq.RedisClientOpt{
			Addr:     addr,
			PoolSize: max(cfg.Producers*cfg.Concurrency, 16),
		})
		var prodWg sync.WaitGroup
		for pIdx := 0; pIdx < cfg.Producers; pIdx++ {
			owned := []int{}
			if cfg.Producers >= cfg.Queues {
				owned = append(owned, pIdx%cfg.Queues)
			} else {
				for q := pIdx; q < cfg.Queues; q += cfg.Producers {
					owned = append(owned, q)
				}
			}
			for lane := 0; lane < cfg.Concurrency; lane++ {
				prodWg.Add(1)
				go func(id int, qs []int) {
					defer prodWg.Done()
					rr := id
					base := makePayload(0, cfg.PayloadBytes)
					for phase.Load() != phaseStop {
						q := qs[rr%len(qs)]
						rr++
						if inFlight[q].Load() >= maxInFlight {
							time.Sleep(time.Millisecond)
							continue
						}
						inFlight[q].Add(1)
						buf := make([]byte, len(base))
						copy(buf, base)
						t0 := time.Since(origin).Nanoseconds()
						binary.BigEndian.PutUint64(buf[0:8], uint64(t0))
						binary.BigEndian.PutUint64(buf[8:16], uint64(q))
						task := asynq.NewTask(taskType, buf)
						_, err := client.Enqueue(task, asynq.Queue(fmt.Sprintf("q%d", q)),
							asynq.MaxRetry(0))
						if err != nil {
							inFlight[q].Add(-1)
							if phase.Load() != phaseStop {
								errs.Add(1)
								fmt.Fprintf(os.Stderr, "asynq enqueue error: %v\n", err)
							}
							continue
						}
						dt := float64(time.Since(origin).Nanoseconds()-t0) / 1e6
						if phase.Load() == phaseMeasure {
							enqHist.record(dt, -1)
							enqueued.Add(1)
						}
					}
				}(pIdx*cfg.Concurrency+lane, owned)
			}
		}

		if cfg.Warmup > 0 {
			time.Sleep(time.Duration(cfg.Warmup) * time.Second)
		}
		measureStartNs.Store(time.Since(origin).Nanoseconds())
		phase.Store(phaseMeasure)
		time.Sleep(time.Duration(cfg.Duration) * time.Second)
		phase.Store(phaseStop)
		elapsedSec = math.Max(0.001, float64(time.Since(origin).Nanoseconds()-measureStartNs.Load())/1e9)
		prodWg.Wait()
		client.Close()
	}

	for _, srv := range servers {
		srv.Shutdown()
	}

	isDrain := cfg.Mode == "drain"
	primaryHist := waitHist
	if isDrain {
		primaryHist = procHist
	}
	var primary map[string]any
	if !isDrain {
		primary = waitHist.summary()
	}
	effectiveTime := float64(cfg.Duration)
	if isDrain {
		effectiveTime = elapsedSec
	}
	totalThreads := cfg.Consumers
	if !isDrain {
		totalThreads = cfg.Producers + cfg.Consumers
	}
	series := make(map[string]any, len(primaryHist.seconds))
	for sec, sb := range primaryHist.seconds {
		var maxLat any = sb.MaxMs
		if isDrain {
			maxLat = nil
		}
		series[strconv.Itoa(sec)] = map[string]any{
			"Count":       sb.Count,
			"Max Latency": maxLat,
		}
	}
	handlerCount := handled.Load()
	enqCount := enqueued.Load()
	var avgLat, p50Lat, p99Lat, p999Lat, maxLat any
	if primary != nil {
		avgLat = primary["avg"]
		p50Lat = primary["p50"]
		p99Lat = primary["p99"]
		p999Lat = primary["p999"]
		maxLat = primary["max"]
	}
	fwStats := frameworkReport(cfg, elapsedSec, effectiveTime, handlerCount,
		enqCount, errs.Load(), enqHist, waitHist)
	report := map[string]any{
		"configuration": map[string]any{
			"threads":       totalThreads,
			"clients":       cfg.Concurrency,
			"pipeline":      1,
			"test_time":     math.Round(effectiveTime*1000) / 1000,
			"key_maximum":   cfg.Queues - 1,
			"mode":          cfg.Mode,
			"queues":        cfg.Queues,
			"payload_bytes": cfg.PayloadBytes,
		},
		"ALL STATS": map[string]any{
			"Totals": map[string]any{
				"Count":           handlerCount,
				"Ops/sec":         float64(handlerCount) / effectiveTime,
				"Average Latency": avgLat,
				"Percentile Latencies": map[string]any{
					"p50.00": p50Lat,
					"p99.00": p99Lat,
					"p99.90": p999Lat,
				},
				"Max Latency": maxLat,
				"Time-Serie":  series,
			},
		},
		"framework_stats": fwStats,
	}
	if cfg.JSONOutFile != "" {
		if err := os.MkdirAll(filepath.Dir(cfg.JSONOutFile), 0o755); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		raw, _ := json.MarshalIndent(report, "", "  ")
		if err := os.WriteFile(cfg.JSONOutFile, append(raw, '\n'), 0o644); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
	ok := errs.Load() == 0 && handlerCount > 0
	status := "COMPLETE"
	if !ok {
		status = "FAILED"
	}
	roundOrNil := func(v any) any {
		if v == nil {
			return nil
		}
		return math.Round(v.(float64)*1000) / 1000
	}
	summary, _ := json.Marshal(map[string]any{
		"status":                            status,
		"status_scope":                      "benchmark_run",
		"mode":                              cfg.Mode,
		"queues":                            cfg.Queues,
		"handler_invocations":               handlerCount,
		"throughput_metric":                 "handler_invocations",
		"acknowledged_completions_observed": false,
		"latency_metric":                    fwStats["latency_metric"],
		"ops_per_sec":                       math.Round(float64(handlerCount) / effectiveTime),
		"p50_ms":                            roundOrNil(p50Lat),
		"p99_ms":                            roundOrNil(p99Lat),
		"p999_ms":                           roundOrNil(p999Lat),
		"max_ms":                            roundOrNil(maxLat),
		"errors":                            errs.Load(),
	})
	fmt.Println(string(summary))
	if !ok {
		os.Exit(1)
	}
}
