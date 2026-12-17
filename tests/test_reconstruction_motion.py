"""固定相机下测试连续视角指标，独立于 GPU 渲染依赖。"""

import pytest

torch = pytest.importorskip('torch')

from tools.evaluate_reconstruction_motion import camera_rays, evaluate_pair, frame_metrics, shared_metrics, summarize


def test_reprojection_detects_one_frame_flash_and_rejects_occlusion():
    view = {'width': 16, 'height': 12, 'K': [[15, 0, 8], [0, 15, 6], [0, 0, 1]]}
    rays, focal = camera_rays(view, 'cpu')
    image = torch.full((12, 16, 3), .2)
    image[:, 8:] = .7
    frame = image, torch.ones(12, 16), torch.ones(12, 16), torch.eye(4)
    stable = frame_metrics(frame, frame, frame, rays, focal)
    assert stable['temporal'] == pytest.approx(0, abs=1.e-4)
    assert stable['valid'] == 100
    flash = (image + .1, *frame[1:])
    result = frame_metrics(frame, flash, frame, rays, focal)
    assert result['edge'] == pytest.approx(25.5, abs=1.e-4)
    hidden = image, frame[1] * 2, *frame[2:]
    rejected = frame_metrics(frame, frame, hidden, rays, focal)
    assert rejected['depth_disagree'] == 100
    assert rejected['temporal'] is None
    report = summarize([dict(frame=i, **row) for i, row in enumerate([stable, result, rejected])])
    assert report['edge']['count'] == 2 and report['edge']['peak_frame'] == 1
    assert summarize([]) == {}
    with pytest.raises(ValueError):
        camera_rays(dict(view, radial=[.1]), 'cpu')


def test_pair_residuals_use_same_visibility_and_report_edge_disagreement(tmp_path):
    a = (torch.tensor([1., 2., 3., 99.]), torch.tensor([True, True, True, False]),
         torch.tensor([True, True, False, True]))
    b = (torch.tensor([2., 40., 4., 7.]), torch.tensor([True, False, True, True]),
         torch.tensor([True, False, True, True]))
    result = shared_metrics(a, b)
    assert result['valid_pct'] == 50
    assert result['edge_pct'] == 25
    assert result['edge_ref'] == 1 and result['edge_candidate'] == 2
    assert result['either_edge_ref'] == 2 and result['either_edge_candidate'] == 3
    assert shared_metrics(a, (b[0], ~a[1], b[2]))['valid_candidate'] is None
    with pytest.raises(ValueError, match='equal track lengths'):
        evaluate_pair(None, [{}] * 4, None, [{}] * 3, tmp_path)
