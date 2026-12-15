package main

import (
	"context"
	"encoding/binary"
	"sync/atomic"
	"testing"
	"time"

	"github.com/hibiken/asynq"
)

func TestHandlerMetricsDoNotClaimAcknowledgement(t *testing.T) {
	cfg := config{Mode: "steady", Queues: 1}
	origin := time.Now().Add(-time.Second)
	var phase atomic.Int32
	var measureStart, handled atomic.Int64
	phase.Store(phaseMeasure)
	inFlight := make([]atomic.Int64, 1)
	inFlight[0].Store(1)
	waitHist, handlerHist := newHist(), newHist()
	observer := taskObserver{
		cfg: cfg, origin: origin, phase: &phase, measureStartNs: &measureStart,
		handled: &handled, inFlight: inFlight, waitHist: waitHist, handlerHist: handlerHist,
	}
	payload := makePayload(int64(100*time.Millisecond), 16)
	binary.BigEndian.PutUint64(payload[8:16], 0)
	if err := observer.handle(context.Background(), asynq.NewTask(taskType, payload)); err != nil {
		t.Fatal(err)
	}
	if handled.Load() != 1 || inFlight[0].Load() != 0 || waitHist.count != 1 {
		t.Fatalf("unexpected handler metrics: handled=%d inFlight=%d pickup samples=%d",
			handled.Load(), inFlight[0].Load(), waitHist.count)
	}
	if waitHist.sumMs < 800 || waitHist.sumMs > 10000 {
		t.Fatalf("pickup latency %g ms does not reflect enqueue-to-pickup time", waitHist.sumMs)
	}
	report := frameworkReport(cfg, 2, 2, handled.Load(), 1, 0, newHist(), waitHist)
	if report["throughput_metric"] != "handler_invocations" ||
		report["latency_metric"] != "enqueue_to_handler_pickup" ||
		report["handler_invocations_per_sec"] != float64(0.5) {
		t.Fatalf("incorrect metric labels or throughput: %#v", report)
	}
	if report["acknowledged_completions_observed"] != false ||
		report["completed_count"] != nil || report["completed_ops_per_sec"] != nil ||
		report["e2e_latency_ms"] != nil || report["queue_wait_latency_ms"] != nil ||
		report["drain_complete"] != nil {
		t.Fatalf("handler invocation incorrectly reported as an acknowledgement: %#v", report)
	}
}

func TestDrainTargetIsNotReportedAsAcknowledged(t *testing.T) {
	cfg := config{Mode: "drain", Jobs: 1}
	var phase atomic.Int32
	var measureStart, handled atomic.Int64
	phase.Store(phaseMeasure)
	waitHist, handlerHist := newHist(), newHist()
	observer := taskObserver{
		cfg: cfg, origin: time.Now(), phase: &phase, measureStartNs: &measureStart,
		handled: &handled, waitHist: waitHist, handlerHist: handlerHist,
	}
	if err := observer.handle(context.Background(), asynq.NewTask(taskType, nil)); err != nil {
		t.Fatal(err)
	}
	report := frameworkReport(cfg, 1, 1, handled.Load(), 0, 0, newHist(), waitHist)
	if phase.Load() != phaseStop || report["handler_target_reached"] != true {
		t.Fatalf("handler target was not recorded: %#v", report)
	}
	if report["drain_complete"] != nil || report["completed_count"] != nil ||
		report["latency_metric"] != nil || report["queue_wait_latency_ms"] != nil {
		t.Fatalf("unobserved drain completion or latency was reported: %#v", report)
	}
}
