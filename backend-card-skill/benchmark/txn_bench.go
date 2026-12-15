// Standalone MULTI/EXEC client: go build -o txn_bench txn_bench.go.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"math/rand"
	"net"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

const writes = 50

type config struct {
	Address      string        `json:"address"`
	Keyspace     int           `json:"keyspace"`
	PrefillSpace int           `json:"prefill_keyspace"`
	Keys         int           `json:"distinct_keys"`
	Threads      int           `json:"threads"`
	PerThread    int           `json:"connections_per_thread"`
	Connections  int           `json:"connections"`
	Duration     time.Duration `json:"duration_ns"`
	Transactions int           `json:"transactions_per_connection"`
	Seed         int64         `json:"seed"`
	Timeout      time.Duration `json:"io_timeout_ns"`
	Prefill      bool          `json:"prefill"`
	Pipeline     int           `json:"pipeline"`
	MemtierJSON  string        `json:"memtier_json"`
}

func (c config) validate() error {
	if c.Keyspace < 1 || c.Keys < 1 || c.Keys > writes || c.Keys > c.Keyspace {
		return fmt.Errorf("require 1 <= keys <= min(%d, keyspace)", writes)
	}
	if c.PrefillSpace < 0 || (c.PrefillSpace > 0 && c.PrefillSpace < c.Keyspace) {
		return errors.New("-prefill-keyspace must be 0 or >= -keyspace")
	}
	if c.Threads < 1 || c.PerThread < 1 || c.Duration <= 0 || c.Timeout <= 0 ||
		c.Transactions < 0 {
		return errors.New("-t/-c/duration/timeout must be positive; transactions must be >= 0")
	}
	if c.Pipeline != 1 {
		return errors.New("-pipeline must be 1: one transaction in flight per connection")
	}
	return nil
}

func key(id int) string {
	return fmt.Sprintf("txbench:%056d", id)
}

func appendCommand(dst []byte, args ...string) []byte {
	dst = append(dst, '*')
	dst = strconv.AppendInt(dst, int64(len(args)), 10)
	dst = append(dst, '\r', '\n')
	for _, arg := range args {
		dst = append(dst, '$')
		dst = strconv.AppendInt(dst, int64(len(arg)), 10)
		dst = append(dst, '\r', '\n')
		dst = append(dst, arg...)
		dst = append(dst, '\r', '\n')
	}
	return dst
}

func transaction(dst []byte, rng *rand.Rand, c config, ids []int) []byte {
	for i := range ids {
		for {
			id := rng.Intn(c.Keyspace)
			duplicate := false
			for _, prev := range ids[:i] {
				if prev == id {
					duplicate = true
					break
				}
			}
			if !duplicate {
				ids[i] = id
				break
			}
		}
	}
	dst = appendCommand(dst[:0], "MULTI")
	for i := 0; i < writes; i++ {
		dst = appendCommand(dst, "SET", key(ids[i%len(ids)]), strings.Repeat("v", 64))
	}
	return appendCommand(dst, "EXEC")
}

func expect(reader *bufio.Reader, want string) error {
	got, err := reader.ReadSlice('\n')
	if err != nil {
		return err
	}
	if string(got) != want {
		return fmt.Errorf("expected %q, got %q", want, got)
	}
	return nil
}

func execute(conn net.Conn, reader *bufio.Reader, payload []byte, timeout time.Duration) error {
	if err := conn.SetDeadline(time.Now().Add(timeout)); err != nil {
		return err
	}
	for len(payload) > 0 {
		n, err := conn.Write(payload)
		if err != nil {
			return err
		}
		if n == 0 {
			return io.ErrShortWrite
		}
		payload = payload[n:]
	}
	if err := expect(reader, "+OK\r\n"); err != nil {
		return fmt.Errorf("MULTI: %w", err)
	}
	for i := 0; i < writes; i++ {
		if err := expect(reader, "+QUEUED\r\n"); err != nil {
			return fmt.Errorf("SET %d queue: %w", i, err)
		}
	}
	if err := expect(reader, fmt.Sprintf("*%d\r\n", writes)); err != nil {
		return fmt.Errorf("EXEC array: %w", err)
	}
	for i := 0; i < writes; i++ {
		if err := expect(reader, "+OK\r\n"); err != nil {
			return fmt.Errorf("EXEC SET %d: %w", i, err)
		}
	}
	return nil
}

func prefill(c config) error {
	keyspace := c.PrefillSpace
	if keyspace == 0 {
		keyspace = c.Keyspace
	}
	conn, err := net.DialTimeout("tcp", c.Address, c.Timeout)
	if err != nil {
		return err
	}
	defer conn.Close()
	reader := bufio.NewReader(conn)
	payload := make([]byte, 0, 50000)
	for first := 0; first < keyspace; first += 256 {
		n := min(256, keyspace-first)
		payload = payload[:0]
		for i := 0; i < n; i++ {
			payload = appendCommand(payload, "SET", key(first+i), strings.Repeat("v", 64))
		}
		if err := conn.SetDeadline(time.Now().Add(c.Timeout)); err != nil {
			return err
		}
		if _, err := io.Copy(conn, bytes.NewReader(payload)); err != nil {
			return err
		}
		for i := 0; i < n; i++ {
			if err := expect(reader, "+OK\r\n"); err != nil {
				return err
			}
		}
	}
	return nil
}

type second struct {
	Count         uint64
	Sum, Min, Max time.Duration
}

func (s *second) add(o second) {
	if o.Count == 0 {
		return
	}
	if s.Count == 0 || o.Min < s.Min {
		s.Min = o.Min
	}
	s.Count += o.Count
	s.Sum += o.Sum
	s.Max = max(s.Max, o.Max)
}

type sample struct {
	Histogram [8192]uint64
	Count     uint64
	After     uint64
	Sum       time.Duration
	Min       time.Duration
	Max       time.Duration
	MaxAfter  time.Duration
	Seconds   []second
	Started   time.Time
	CPU       float64
	Err       error
}

func (s *sample) observe(latency time.Duration, elapsed time.Duration) {
	bucket := int(math.Ceil(math.Log1p(float64(latency)) / math.Log1p(0.01)))
	s.Histogram[bucket]++
	if s.Count == 0 || latency < s.Min {
		s.Min = latency
	}
	s.Count++
	s.Sum += latency
	s.Max = max(s.Max, latency)
	if elapsed >= time.Second {
		s.After++
		s.MaxAfter = max(s.MaxAfter, latency)
	}

	// Completion second, as in memtier's Time-Serie.
	i := int((elapsed + latency) / time.Second)
	for len(s.Seconds) <= i {
		s.Seconds = append(s.Seconds, second{})
	}
	s.Seconds[i].add(second{Count: 1, Sum: latency, Min: latency, Max: latency})
}

func (s *sample) merge(o *sample) {
	if o.Count > 0 && (s.Count == 0 || o.Min < s.Min) {
		s.Min = o.Min
	}
	s.Count += o.Count
	s.After += o.After
	s.Sum += o.Sum
	s.Max = max(s.Max, o.Max)
	s.MaxAfter = max(s.MaxAfter, o.MaxAfter)
	for i, n := range o.Histogram {
		s.Histogram[i] += n
	}
	for len(s.Seconds) < len(o.Seconds) {
		s.Seconds = append(s.Seconds, second{})
	}
	for i := range o.Seconds {
		s.Seconds[i].add(o.Seconds[i])
	}
}

func ms(d time.Duration) float64 {
	return float64(d) / 1e6
}

// memtierJSON mirrors the parts of memtier_benchmark's --json-out-file that the benchmark
// scripts read; one transaction counts as one request.
func memtierJSON(c config, s *sample, elapsed time.Duration) map[string]any {
	host, port, _ := net.SplitHostPort(c.Address)
	stats := func(n uint64, sum, lo, hi time.Duration, seconds float64) map[string]any {
		avg := 0.0
		if n > 0 {
			avg = ms(sum) / float64(n)
		}
		return map[string]any{"Count": n, "Ops/sec": float64(n) / seconds,
			"Average Latency": avg, "Latency": avg, "Min Latency": ms(lo), "Max Latency": ms(hi)}
	}
	series := make(map[string]any, len(s.Seconds))
	for i, sec := range s.Seconds {
		series[strconv.Itoa(i)] = stats(sec.Count, sec.Sum, sec.Min, sec.Max, 1)
	}
	totals := stats(s.Count, s.Sum, s.Min, s.Max, elapsed.Seconds())
	totals["Percentile Latencies"] = map[string]float64{"p50.00": s.percentile(.5),
		"p99.00": s.percentile(.99), "p99.90": s.percentile(.999)}
	totals["Time-Serie"] = series
	testTime := int(math.Round(c.Duration.Seconds()))
	if c.Transactions > 0 {
		testTime = max(1, int(math.Ceil(elapsed.Seconds())))
	}
	start := s.Started.UnixMilli()
	return map[string]any{
		"configuration": map[string]any{
			"server": host, "port": port, "threads": c.Threads, "clients": c.PerThread,
			"pipeline": c.Pipeline, "test_time": testTime, "key_maximum": c.Keyspace - 1,
			"ratio": "MULTI/EXEC", "transaction": map[string]any{"keyspace": c.Keyspace,
				"prefill_keyspace": c.prefillKeyspace(), "distinct_keys": c.Keys, "writes": writes,
				"key_bytes": 64, "value_bytes": 64},
		},
		"ALL STATS": map[string]any{
			"Transactions": totals, "Totals": totals,
			"Runtime": map[string]any{"Start time": start,
				"Finish time":    start + elapsed.Milliseconds(),
				"Total duration": elapsed.Milliseconds()},
		},
	}
}

func (c config) prefillKeyspace() int {
	if c.PrefillSpace > 0 {
		return c.PrefillSpace
	}
	return c.Keyspace
}

func (s *sample) percentile(q float64) float64 {
	rank := uint64(math.Ceil(float64(s.Count) * q))
	var count uint64
	for i, n := range s.Histogram {
		count += n
		if count >= rank && n > 0 {
			return min(math.Expm1(float64(i)*math.Log1p(0.01)), float64(s.Max)) / 1e6
		}
	}
	return 0
}

func run(c config) (sample, time.Duration, error) {
	conns := make([]net.Conn, 0, c.Connections)
	defer func() {
		for _, conn := range conns {
			conn.Close()
		}
	}()
	for i := 0; i < c.Connections; i++ {
		conn, err := net.DialTimeout("tcp", c.Address, c.Timeout)
		if err != nil {
			return sample{}, 0, err
		}
		conns = append(conns, conn)
	}
	results := make([]sample, len(conns))
	startGate := make(chan struct{})
	cancel := make(chan struct{})
	var stop sync.Once
	var ready, done sync.WaitGroup
	ready.Add(len(conns))
	done.Add(len(conns))
	var start time.Time
	for i, conn := range conns {
		go func(i int, conn net.Conn) {
			defer done.Done()
			rng := rand.New(rand.NewSource(c.Seed + int64(i)))
			ids := make([]int, c.Keys)
			payload := make([]byte, 0, writes*192)
			reader := bufio.NewReader(conn)
			s := &results[i]
			ready.Done()
			<-startGate
			for c.Transactions == 0 || s.Count < uint64(c.Transactions) {
				select {
				case <-cancel:
					return
				default:
				}
				if c.Transactions == 0 && time.Since(start) >= c.Duration {
					break
				}
				payload = transaction(payload, rng, c, ids)
				sent := time.Now()
				if err := execute(conn, reader, payload, c.Timeout); err != nil {
					s.Err = fmt.Errorf("connection %d: %w", i, err)
					stop.Do(func() { close(cancel) })
					return
				}
				s.observe(time.Since(sent), sent.Sub(start))
			}
		}(i, conn)
	}
	ready.Wait()
	before, err := cpuSeconds()
	if err != nil {
		close(cancel)
		close(startGate)
		done.Wait()
		return sample{}, 0, err
	}
	start = time.Now()
	close(startGate)
	done.Wait()
	elapsed := time.Since(start)
	after, err := cpuSeconds()
	if err != nil {
		return sample{}, elapsed, err
	}
	total := sample{Started: start.UTC(), CPU: after - before}
	for i := range results {
		if results[i].Err != nil {
			return sample{}, elapsed, results[i].Err
		}
		total.merge(&results[i])
	}
	return total, elapsed, nil
}

func cpuSeconds() (float64, error) {
	var usage syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &usage); err != nil {
		return 0, err
	}
	return float64(usage.Utime.Sec+usage.Stime.Sec) +
		float64(usage.Utime.Usec+usage.Stime.Usec)/1e6, nil
}

func main() {
	var c config
	flag.StringVar(&c.Address, "address", "127.0.0.1:6379", "RESP2 host:port (local or remote)")
	flag.IntVar(&c.Keyspace, "keyspace", 1000, "exact number of possible keys, IDs 0..N-1")
	flag.IntVar(&c.PrefillSpace, "prefill-keyspace", 0,
		"number of txbench: keys to prefill; 0 uses -keyspace")
	flag.IntVar(&c.Keys, "keys", 10, "distinct uniformly sampled keys per transaction")
	flag.IntVar(&c.Threads, "t", 1, "client threads (GOMAXPROCS), as memtier -t")
	flag.IntVar(&c.PerThread, "c", 1, "connections per thread, as memtier -c; one in-flight "+
		"transaction each")
	flag.IntVar(&c.Pipeline, "pipeline", 1, "must be 1; accepted for memtier-style commands")
	flag.StringVar(&c.MemtierJSON, "json-out-file", "", "also write memtier-compatible JSON")
	flag.DurationVar(&c.Duration, "duration", 10*time.Second, "measurement duration")
	flag.IntVar(&c.Transactions, "transactions", 0, "fixed transactions per connection; 0 = timed")
	flag.Int64Var(&c.Seed, "seed", 1, "base seed; connection i uses seed+i")
	flag.DurationVar(&c.Timeout, "timeout", 5*time.Second, "connect and transaction timeout")
	flag.BoolVar(&c.Prefill, "prefill", true, "overwrite all txbench: keys before measurement")
	prefillOnly := flag.Bool("prefill-only", false, "overwrite all txbench: keys, then exit")
	flag.Parse()
	c.Connections = c.Threads * c.PerThread
	err := c.validate()
	if err == nil {
		runtime.GOMAXPROCS(c.Threads)
	}
	if err == nil && flag.NArg() != 0 {
		err = errors.New("unexpected positional arguments")
	}
	if err == nil && (c.Prefill || *prefillOnly) {
		err = prefill(c)
	}
	if err == nil && *prefillOnly {
		return
	}
	var s sample
	var elapsed time.Duration
	if err == nil {
		s, elapsed, err = run(c)
	}
	if err == nil && s.Count == 0 {
		err = errors.New("no committed transactions")
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	result := map[string]any{
		"status": "COMPLETE", "config": c, "started_utc": s.Started,
		"go_version": runtime.Version(), "gomaxprocs": runtime.GOMAXPROCS(0),
		"writes_per_transaction": writes, "key_bytes": 64, "value_bytes": 64,
		"committed_transactions": s.Count, "set_commands": s.Count * writes,
		"elapsed_seconds": elapsed.Seconds(), "transactions_per_second": float64(s.Count) /
			elapsed.Seconds(), "set_commands_per_second": float64(s.Count*writes) / elapsed.Seconds(),
		"p50_ms_upper_bound": s.percentile(.5), "p99_ms_upper_bound": s.percentile(.99),
		"p999_ms_upper_bound": s.percentile(.999), "max_ms": float64(s.Max) / 1e6,
		"latency_histogram_relative_error": 0.01, "client_cpu_seconds": s.CPU,
		"client_cpu_percent": s.CPU / elapsed.Seconds() * 100,
	}
	if s.After > 0 {
		result["max_after_first_second_ms"] = float64(s.MaxAfter) / 1e6
	}
	if c.MemtierJSON != "" {
		data, err := json.MarshalIndent(memtierJSON(c, &s, elapsed), "", "  ")
		if err == nil {
			err = os.WriteFile(c.MemtierJSON, append(data, '\n'), 0o644)
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	if err := encoder.Encode(result); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
