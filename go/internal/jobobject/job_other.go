//go:build !windows

package jobobject

import "os/exec"

type Job struct{}

func New() (*Job, error)              { return &Job{}, nil }
func (j *Job) AssignCmd(*exec.Cmd) error { return nil }
func (j *Job) Close() error           { return nil }
func HideConsole(*exec.Cmd)           {}
