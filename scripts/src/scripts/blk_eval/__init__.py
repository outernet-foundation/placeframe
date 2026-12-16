"""Localization accuracy of an Insta360 map, measured against a BLK360 laser-scan reference.

The protocol (design/blk360-reference-evaluation.md):

1. stations   -- read the BLK360's per-station scans (PTX), each a structured range image with its
                 registration into the common BLK frame.
2. crops      -- render pinhole crops from each station's own scan, centred on the scanner, so every
                 crop pixel carries a colour and a laser range.
3. ground_truth -- localize each test image against the crops: keypoints matched to a crop are lifted
                 to 3D through its range image, and PnP gives the image's pose in the BLK frame.
4. register   -- place the Insta360 map in the BLK frame with one rigid (or similarity) transform,
                 fit to 3D-3D pairs: an SfM point of the map against the laser point its keypoint
                 matched. Nothing about the map itself changes.
5. evaluate   -- compare method A's localizations (howard-test localize against the Insta360 map)
                 with the ground truth: alignment-free relative-pose error by distance, and absolute
                 error after a held-out rigid alignment.
"""
