// Standalone Sorted Set benchmark client: go build -o zset_bench zset_bench.go.
// Covers Valkey PR #4206 heavy ZSET workloads: ZRANGEBYSCORE, ZRANK, ZCOUNT, ZADD updates.
package main

import (
	"bufio"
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
	"sync"
	"syscall"
	"time"
)

type config struct {
	Address          string        `json:"address"`
	Sets             int           `json:"sets"`
	Members          int           `json:"members_per_set"`
	MemberBytes      int           `json:"member_bytes"`
	Op               string        `json:"op"`
	Window           int           `json:"window"`
	FillOrder        string        `json:"fill_order"`
	Threads          int           `json:"threads"`
	PerThread        int           `json:"connections_per_thread"`
	Connections      int           `json:"connections"`
	Pipeline         int           `json:"pipeline"`
	Duration         time.Duration `json:"duration_ns"`
	Requests         int           `json:"requests_per_connection"`
	Seed             int64         `json:"seed"`
	Timeout          time.Duration `json:"io_timeout_ns"`
	PrefillThreads   int           `json:"prefill_threads"`
	PrefillPipeline  int           `json:"prefill_pipeline"`
	PrefillBatchSize int           `json:"prefill_batch_size"`
	Prefill          bool          `json:"prefill"`
	MemtierJSON      string        `json:"memtier_json"`
}

func (c config) validate() error {
	switch c.Op {
	case "zrangebyscore", "zrank", "zcount", "zadd_update":
	default:
		return fmt.Errorf("invalid -op %q; want zrangebyscore, zrank, zcount, or zadd_update", c.Op)
	}
	if c.FillOrder != "random" && c.FillOrder != "sequential" {
		return fmt.Errorf("invalid -fill-order %q; want random or sequential", c.FillOrder)
	}
	if c.Sets < 1 || c.Members < 1 || c.MemberBytes < 4 {
		return errors.New("-sets/-members must be >= 1 and -member-bytes >= 4")
	}
	if (c.Op == "zrangebyscore" || c.Op == "zcount") && (c.Window < 1 || c.Window > c.Members) {
		return fmt.Errorf("-window must be in [1, %d]", c.Members)
	}
	if c.Threads < 1 || c.PerThread < 1 || c.Pipeline < 1 || c.Duration <= 0 ||
		c.Timeout <= 0 || c.Requests < 0 || c.PrefillThreads < 1 ||
		c.PrefillPipeline < 1 || c.PrefillBatchSize < 1 {
		return errors.New("-t/-c/-pipeline/duration/timeout must be positive; requests >= 0")
	}
	return nil
}

func setKey(setID int) string {
	return fmt.Sprintf("zset:%d", setID)
}

func memberStr(id, width int) string {
	digits := width - 2
	if digits < 1 {
		digits = 1
	}
	return fmt.Sprintf("m:%0*d", digits, id)
}

// gcd computes greatest common divisor for choosing a coprime stride.
func gcd(a, b int) int {
	for b != 0 {
		a, b = b, a%b
	}
	return a
}

// coprimeStride picks a deterministic stride coprime to n for a bijection over [0, n).
func coprimeStride(n int) int {
	if n <= 2 {
		return 1
	}
	stride := int(float64(n)*0.61803398875) | 1
	if stride >= n {
		stride = n - 1
	}
	for stride > 1 && gcd(stride, n) != 1 {
		stride--
	}
	if stride < 1 {
		return 1
	}
	return stride
}

// scoreFor maps member id -> unique integer score in [0, members).
func scoreFor(setID, memberID, members, stride int, fillOrder string) int {
	if fillOrder == "sequential" {
		return memberID
	}
	offset := (setID*7919 + 104729) % members
	return int((int64(memberID)*int64(stride) + int64(offset)) % int64(members))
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

func writeAll(conn net.Conn, buf []byte, timeout time.Duration) error {
	if err := conn.SetWriteDeadline(time.Now().Add(timeout)); err != nil {
		return err
	}
	for len(buf) > 0 {
		n, err := conn.Write(buf)
		if err != nil {
			return err
		}
		if n == 0 {
			return io.ErrShortWrite
		}
		buf = buf[n:]
	}
	return nil
}

func readLine(r *bufio.Reader) ([]byte, error) {
	line, err := r.ReadSlice('\n')
	if err != nil {
		return nil, err
	}
	if len(line) < 2 || line[len(line)-2] != '\r' {
		return nil, fmt.Errorf("malformed RESP line %q", line)
	}
	return line[:len(line)-2], nil
}

func readBulk(r *bufio.Reader) error {
	line, err := readLine(r)
	if err != nil {
		return err
	}
	if len(line) == 0 || line[0] != '$' {
		return fmt.Errorf("expected bulk string, got %q", line)
	}
	n, err := strconv.Atoi(string(line[1:]))
	if err != nil {
		return err
	}
	if n < 0 {
		return nil
	}
	if _, err := io.CopyN(io.Discard, r, int64(n+2)); err != nil {
		return err
	}
	return nil
}

func readIntReply(r *bufio.Reader) (int64, error) {
	line, err := readLine(r)
	if err != nil {
		return 0, err
	}
	if len(line) == 0 || line[0] != ':' {
		return 0, fmt.Errorf("expected integer reply, got %q", line)
	}
	return strconv.ParseInt(string(line[1:]), 10, 64)
}

func readArrayReply(r *bufio.Reader) (int, error) {
	line, err := readLine(r)
	if err != nil {
		return 0, err
	}
	if len(line) == 0 || line[0] != '*' {
		return 0, fmt.Errorf("expected array reply, got %q", line)
	}
	n, err := strconv.Atoi(string(line[1:]))
	if err != nil || n < 0 {
		return 0, fmt.Errorf("invalid array length %q", line)
	}
	for i := 0; i < n; i++ {
		if err := readBulk(r); err != nil {
			return 0, err
		}
	}
	return n, nil
}

func prefill(c config) error {
	stride := coprimeStride(c.Members)
	workers := c.PrefillThreads
	type chunk struct {
		setID int
		start int
		end   int
	}
	chunks := make(chan chunk, workers*4)
	errCh := make(chan error, workers)
	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			conn, err := net.DialTimeout("tcp", c.Address, c.Timeout)
			if err != nil {
				errCh <- err
				return
			}
			defer conn.Close()
			reader := bufio.NewReaderSize(conn, 64*1024)
			buf := make([]byte, 0, c.PrefillBatchSize*c.PrefillPipeline*48)
			args := make([]string, 0, 2+c.PrefillBatchSize*2)
			pending := 0
			flush := func() error {
				if pending == 0 {
					return nil
				}
				if err := writeAll(conn, buf, c.Timeout); err != nil {
					return err
				}
				if err := conn.SetReadDeadline(time.Now().Add(c.Timeout)); err != nil {
					return err
				}
				for i := 0; i < pending; i++ {
					if _, err := readIntReply(reader); err != nil {
						return err
					}
				}
				buf = buf[:0]
				pending = 0
				return nil
			}
			for ch := range chunks {
				args = append(args[:0], "ZADD", setKey(ch.setID))
				for id := ch.start; id < ch.end; id++ {
					sc := scoreFor(ch.setID, id, c.Members, stride, c.FillOrder)
					args = append(args, strconv.Itoa(sc), memberStr(id, c.MemberBytes))
				}
				buf = appendCommand(buf, args...)
				pending++
				if pending >= c.PrefillPipeline {
					if err := flush(); err != nil {
						errCh <- err
						return
					}
				}
			}
			if err := flush(); err != nil {
				errCh <- err
				return
			}
		}()
	}

	go func() {
		for s := 0; s < c.Sets; s++ {
			for start := 0; start < c.Members; start += c.PrefillBatchSize {
				end := min(start+c.PrefillBatchSize, c.Members)
				chunks <- chunk{setID: s, start: start, end: end}
			}
		}
		close(chunks)
	}()

	wg.Wait()
	close(errCh)
	for err := range errCh {
		if err != nil {
			return err
		}
	}
	return nil
}

func appendQuery(dst []byte, rng *rand.Rand, c config, keys []string) []byte {
	key := keys[rng.Intn(len(keys))]
	switch c.Op {
	case "zrangebyscore":
		lo := rng.Intn(c.Members - c.Window + 1)
		hi := lo + c.Window - 1
		return appendCommand(dst, "ZRANGEBYSCORE", key, strconv.Itoa(lo), strconv.Itoa(hi))
	case "zrank":
		id := rng.Intn(c.Members)
		return appendCommand(dst, "ZRANK", key, memberStr(id, c.MemberBytes))
	case "zcount":
		lo := rng.Intn(c.Members - c.Window + 1)
		hi := lo + c.Window - 1
		return appendCommand(dst, "ZCOUNT", key, strconv.Itoa(lo), strconv.Itoa(hi))
	case "zadd_update":
		id := rng.Intn(c.Members)
		score := rng.Intn(c.Members)
		return appendCommand(dst, "ZADD", key, strconv.Itoa(score), memberStr(id, c.MemberBytes))
	default:
		panic("unreachable op " + c.Op)
	}
}

func readQueryReply(r *bufio.Reader, c config) error {
	switch c.Op {
	case "zrangebyscore":
		n, err := readArrayReply(r)
		if err != nil {
			return err
		}
		if n != c.Window {
			return fmt.Errorf("ZRANGEBYSCORE returned %d items, want %d", n, c.Window)
		}
		return nil
	case "zrank":
		rank, err := readIntReply(r)
		if err != nil {
			return err
		}
		if rank < 0 || rank >= int64(c.Members) {
			return fmt.Errorf("ZRANK returned %d outside [0, %d)", rank, c.Members)
		}
		return nil
	case "zcount":
		cnt, err := readIntReply(r)
		if err != nil {
			return err
		}
		if cnt != int64(c.Window) {
			return fmt.Errorf("ZCOUNT returned %d, want %d", cnt, c.Window)
		}
		return nil
	case "zadd_update":
		added, err := readIntReply(r)
		if err != nil {
			return err
		}
		if added != 0 {
			return fmt.Errorf("ZADD update added %d new members, want 0", added)
		}
		return nil
	default:
		return fmt.Errorf("unknown op %q", c.Op)
	}
}

type second struct {
	Count uint64
	Sum   time.Duration
	Min   time.Duration
	Max   time.Duration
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
	Count     uint64
	After     uint64
	Sum       time.Duration
	Min       time.Duration
	Max       time.Duration
	MaxAfter  time.Duration
	Histogram [2600]uint64
	Seconds   []second
	Started   time.Time
	CPU       float64
	Err       error
}

func (s *sample) observe(latency time.Duration, elapsed time.Duration, count uint64) {
	bucket := int(math.Ceil(math.Log1p(float64(latency)) / math.Log1p(0.01)))
	if bucket >= len(s.Histogram) {
		bucket = len(s.Histogram) - 1
	}
	s.Histogram[bucket] += count
	if s.Count == 0 || latency < s.Min {
		s.Min = latency
	}
	s.Count += count
	s.Sum += latency * time.Duration(count)
	s.Max = max(s.Max, latency)
	if elapsed >= time.Second {
		s.After += count
		s.MaxAfter = max(s.MaxAfter, latency)
	}
	i := int((elapsed + latency) / time.Second)
	for len(s.Seconds) <= i {
		s.Seconds = append(s.Seconds, second{})
	}
	s.Seconds[i].add(second{
		Count: count, Sum: latency * time.Duration(count), Min: latency, Max: latency,
	})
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

func ms(d time.Duration) float64 {
	return float64(d) / 1e6
}

func cpuSeconds() (float64, error) {
	var u syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &u); err != nil {
		return 0, err
	}
	return float64(u.Utime.Sec+u.Stime.Sec) + float64(u.Utime.Usec+u.Stime.Usec)/1e6, nil
}

func memtierJSON(c config, s *sample, elapsed time.Duration) map[string]any {
	host, port, _ := net.SplitHostPort(c.Address)
	stats := func(n uint64, sum, lo, hi time.Duration, seconds float64) map[string]any {
		avg := 0.0
		if n > 0 {
			avg = ms(sum) / float64(n)
		}
		return map[string]any{
			"Count": n, "Ops/sec": float64(n) / seconds,
			"Average Latency": avg, "Latency": avg,
			"Min Latency": ms(lo), "Max Latency": ms(hi),
		}
	}
	series := make(map[string]any, len(s.Seconds))
	for i, sec := range s.Seconds {
		series[strconv.Itoa(i)] = stats(sec.Count, sec.Sum, sec.Min, sec.Max, 1)
	}
	elapsedSec := elapsed.Seconds()
	if elapsedSec <= 0 {
		elapsedSec = 1e-9
	}
	totals := stats(s.Count, s.Sum, s.Min, s.Max, elapsedSec)
	totals["Percentile Latencies"] = map[string]float64{
		"p50.00": s.percentile(.5),
		"p99.00": s.percentile(.99),
		"p99.90": s.percentile(.999),
	}
	totals["Time-Serie"] = series
	testTime := elapsedSec
	start := s.Started.UnixMilli()
	return map[string]any{
		"configuration": map[string]any{
			"server": host, "port": port, "threads": c.Threads, "clients": c.PerThread,
			"pipeline": c.Pipeline, "test_time": testTime, "key_maximum": c.Sets - 1,
			"zset": map[string]any{
				"sets": c.Sets, "members_per_set": c.Members,
				"member_bytes": c.MemberBytes, "op": c.Op,
				"window": c.Window, "fill_order": c.FillOrder,
			},
		},
		"ALL STATS": map[string]any{
			"Totals": totals,
			"Runtime": map[string]any{
				"Start time":     start,
				"Finish time":    start + elapsed.Milliseconds(),
				"Total duration": elapsed.Milliseconds(),
			},
		},
	}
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
	keys := make([]string, c.Sets)
	for i := range keys {
		keys[i] = setKey(i)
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
			payload := make([]byte, 0, c.Pipeline*96)
			reader := bufio.NewReaderSize(conn, 64*1024)
			s := &results[i]
			ready.Done()
			<-startGate
			for c.Requests == 0 || s.Count < uint64(c.Requests) {
				select {
				case <-cancel:
					return
				default:
				}
				if c.Requests == 0 && time.Since(start) >= c.Duration {
					break
				}
				batch := c.Pipeline
				if c.Requests > 0 {
					rem := int(uint64(c.Requests) - s.Count)
					if rem < batch {
						batch = rem
					}
				}
				payload = payload[:0]
				for k := 0; k < batch; k++ {
					payload = appendQuery(payload, rng, c, keys)
				}
				sent := time.Now()
				if err := writeAll(conn, payload, c.Timeout); err != nil {
					s.Err = fmt.Errorf("connection %d write: %w", i, err)
					stop.Do(func() { close(cancel) })
					return
				}
				if err := conn.SetReadDeadline(time.Now().Add(c.Timeout)); err != nil {
					s.Err = fmt.Errorf("connection %d deadline: %w", i, err)
					stop.Do(func() { close(cancel) })
					return
				}
				for k := 0; k < batch; k++ {
					if err := readQueryReply(reader, c); err != nil {
						s.Err = fmt.Errorf("connection %d reply: %w", i, err)
						stop.Do(func() { close(cancel) })
						return
					}
					s.observe(time.Since(sent), sent.Sub(start), 1)
				}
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
	if total.Count == 0 {
		return sample{}, elapsed, errors.New("no requests completed")
	}
	return total, elapsed, nil
}

func main() {
	c := config{}
	var prefillOnly bool
	flag.StringVar(&c.Address, "address", "127.0.0.1:6379", "server HOST:PORT")
	flag.IntVar(&c.Sets, "sets", 1, "number of sorted sets")
	flag.IntVar(&c.Members, "members", 1_000_000, "members per sorted set")
	flag.IntVar(&c.MemberBytes, "member-bytes", 20, "member string length in bytes")
	flag.StringVar(&c.Op, "op", "zrangebyscore",
		"operation: zrangebyscore, zrank, zcount, or zadd_update")
	flag.IntVar(&c.Window, "window", 100, "score window width for zrangebyscore/zcount")
	flag.StringVar(&c.FillOrder, "fill-order", "random", "prefill score order: random|sequential")
	flag.IntVar(&c.Threads, "t", 4, "client threads (GOMAXPROCS)")
	flag.IntVar(&c.PerThread, "c", 4, "connections per thread")
	flag.IntVar(&c.Pipeline, "pipeline", 10, "pipelined commands per batch")
	flag.DurationVar(&c.Duration, "duration", 30*time.Second, "measurement duration")
	flag.IntVar(&c.Requests, "requests", 0, "exact requests per connection (replaces duration)")
	flag.Int64Var(&c.Seed, "seed", 1, "base RNG seed")
	flag.DurationVar(&c.Timeout, "timeout", 30*time.Second, "per-operation I/O timeout")
	flag.IntVar(&c.PrefillThreads, "prefill-threads", 16, "prefill worker goroutines/connections")
	flag.IntVar(&c.PrefillPipeline, "prefill-pipeline", 8, "pipelined ZADDs per prefill connection")
	flag.IntVar(&c.PrefillBatchSize, "prefill-batch-size", 500, "members per prefill ZADD")
	flag.BoolVar(&c.Prefill, "prefill", true, "prefill all sorted sets before measuring")
	flag.BoolVar(&prefillOnly, "prefill-only", false, "prefill sorted sets and exit")
	flag.StringVar(&c.MemtierJSON, "json-out-file", "", "write memtier-compatible JSON report")
	flag.Parse()

	if err := c.validate(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	c.Connections = c.Threads * c.PerThread
	runtime.GOMAXPROCS(c.Threads)

	if prefillOnly || c.Prefill {
		t0 := time.Now()
		if err := prefill(c); err != nil {
			fmt.Fprintln(os.Stderr, "prefill:", err)
			os.Exit(1)
		}
		if prefillOnly {
			enc := json.NewEncoder(os.Stdout)
			_ = enc.Encode(map[string]any{
				"status":      "PREFILL_COMPLETE",
				"sets":        c.Sets,
				"members":     c.Members,
				"total_items": c.Sets * c.Members,
				"elapsed_sec": time.Since(t0).Seconds(),
			})
			return
		}
	}

	s, elapsed, err := run(c)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if c.MemtierJSON != "" {
		raw, err := json.MarshalIndent(memtierJSON(c, &s, elapsed), "", "  ")
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		if err := os.WriteFile(c.MemtierJSON, append(raw, '\n'), 0o644); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
	out := map[string]any{
		"status":         "COMPLETE",
		"op":             c.Op,
		"sets":           c.Sets,
		"members":        c.Members,
		"count":          s.Count,
		"ops_per_sec":    float64(s.Count) / elapsed.Seconds(),
		"p50_ms":         s.percentile(.5),
		"p99_ms":         s.percentile(.99),
		"p999_ms":        s.percentile(.999),
		"max_ms":         ms(s.Max),
		"max_after_1s":   ms(s.MaxAfter),
		"client_cpu_sec": s.CPU,
	}
	raw, _ := json.Marshal(out)
	fmt.Println(string(raw))
}
