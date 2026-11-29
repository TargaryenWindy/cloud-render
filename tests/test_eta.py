import unittest
from queue_eta import estimate


class EtaTest(unittest.TestCase):
    def test_current_speed_and_step(self):
        jobs = [dict(status='rendering', start=1, end=19, step=2, frame=9,
                     recent_frame_times=[8,12], average_frame_seconds=100)]
        self.assertEqual(estimate(jobs,1,False)['seconds'],50)
        jobs[0]['recent_frame_times']=[3,5]
        self.assertEqual(estimate(jobs,1,False)['seconds'],20)

    def test_parallel_and_waiting(self):
        jobs = [dict(status='rendering', start=1,end=10,frame=5,recent_frame_times=[2]),
                dict(status='rendering',start=1,end=10,frame=5,recent_frame_times=[4]),
                dict(status='queued')]
        result=estimate(jobs,2,False)
        self.assertEqual(result,dict(seconds=40,assumed_projects=1))

    def test_wait_for_current_measurement(self):
        self.assertIsNone(estimate([dict(status='rendering',frame_seconds=None)],1,False)['seconds'])
