from unittest import mock

from dci import dci_kombu


@mock.patch("dci.dci_kombu.dci_config")
def test_publish_enables_retry(m_config):
    """A broker restart must not permanently break publishing.

    Without retry=True the cached Producer keeps a dead channel and every
    later publish fails until the process restarts.
    """
    m_config.CONFIG = {"AMQP_BROKER_URL": "memory://"}
    producer = dci_kombu.KombuProducer()
    producer._producer = mock.Mock()

    producer._publish({"id": "x"}, dci_kombu.RK_JOBS_CREATED)

    kwargs = producer._producer.publish.call_args.kwargs
    assert kwargs["retry"] is True
    assert kwargs["retry_policy"] == dci_kombu.AMQP_RETRY_POLICY
    assert kwargs["declare"] == [producer._dci_exchange]


@mock.patch("dci.dci_kombu.notifications")
@mock.patch("dci.dci_kombu.dci_config")
def test_publish_drops_cached_producer_on_failure(m_config, m_notifications):
    """When publish fails, ensure the broken connection is thrown away and the 
    alert is sent
    """
    m_config.CONFIG = {"AMQP_BROKER_URL": "memory://"}
    producer = dci_kombu.KombuProducer()
    producer._producer = mock.Mock()
    producer._producer.publish.side_effect = OSError("broker gone")

    producer._publish({"id": "x"}, dci_kombu.RK_JOBS_CREATED)

    assert producer._producer is None
    assert m_notifications.send_alert_mail.called
