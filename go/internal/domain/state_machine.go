package domain

import "fmt"

type InvalidTransitionError struct {
	Current ResearchStatus
	Target  ResearchStatus
}

func (e *InvalidTransitionError) Error() string {
	return fmt.Sprintf("invalid research state transition: %s -> %s", e.Current, e.Target)
}

var allowedTransitions = map[ResearchStatus]map[ResearchStatus]bool{
	StatusDraft: {
		StatusPlanned:   true,
		StatusCancelled: true,
	},
	StatusPlanned: {
		StatusRunning:   true,
		StatusCancelled: true,
		StatusFailed:    true,
	},
	StatusRunning: {
		StatusPaused:    true,
		StatusPartial:   true,
		StatusCompleted: true,
		StatusFailed:    true,
		StatusCancelled: true,
	},
	StatusPaused: {
		StatusRunning:   true,
		StatusCancelled: true,
		StatusFailed:    true,
	},
	StatusPartial: {
		StatusRunning:   true,
		StatusCompleted: true,
		StatusCancelled: true,
	},
	StatusCompleted: {},
	StatusFailed: {
		StatusPlanned:   true,
		StatusCancelled: true,
	},
	StatusCancelled: {},
}

func CanTransition(current, target ResearchStatus) bool {
	return allowedTransitions[current][target]
}

func Transition(current, target ResearchStatus) (ResearchStatus, error) {
	if !CanTransition(current, target) {
		return "", &InvalidTransitionError{Current: current, Target: target}
	}
	return target, nil
}
