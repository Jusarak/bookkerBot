PYTHON ?= python3

.PHONY: offline-tests offline-api-tests offline-parking-tests offline-release-tests \
	offline-renewal-tests offline-release-trace
offline-tests:
	$(PYTHON) -B -m unittest discover

offline-api-tests:
	$(PYTHON) -B -m unittest test_parking_api

offline-parking-tests:
	$(PYTHON) -B -m unittest test_parking_booking

offline-release-tests:
	$(PYTHON) -B -m unittest test_parking_release

offline-renewal-tests:
	$(PYTHON) -B -m unittest test_parking_renewal

offline-release-trace:
	BOOKKER_OFFLINE_TRACE=1 $(PYTHON) -B -m unittest \
		test_parking_api.DirectReleaseTests \
		test_parking_renewal.MobileEntryPointTests
