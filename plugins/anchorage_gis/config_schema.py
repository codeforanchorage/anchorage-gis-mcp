"""Pydantic configuration schema for Anchorage GIS plugin."""

from pydantic import Field

from arcgis_hub.config_schema import ArcGISHubPluginConfig


class AnchorageGISPluginConfig(ArcGISHubPluginConfig):
    """Configuration schema for Anchorage GIS plugin.

    The shared fields (portal_base_url, gallery_group_id, org_id,
    city_name, gallery_url, timeout) and their validators come from
    opencontext-arcgis-hub. Added here: the Municipality of Anchorage
    layers footprint_for_parcel, find_address and find_intersection read.
    """

    property_item_id: str = Field(
        default="57d6ff611f444d75a1bf2b4a1d340163",
        description=(
            "Portal item ID of the assessor parcel layer "
            "(PropertyInformation_Hosted) used by footprint_for_parcel"
        ),
    )
    buildings_item_id: str = Field(
        default="56d274594cbc4aa8bac4257edd06d6cf",
        description=(
            "Portal item ID of the building-footprints layer "
            "(Buildings_Hosted) used by footprint_for_parcel"
        ),
    )
    addresses_item_id: str = Field(
        default="b00764a35800462fb337177ccbc352a2",
        description=(
            "Portal item ID of the address-point layer "
            "(Addresses_Hosted) used by find_address"
        ),
    )
    streets_item_id: str = Field(
        default="9072014f74064419b0641bfc701f0ebd",
        description=(
            "Portal item ID of the street-centreline layer "
            "(Streets_Hosted), whose address ranges place a house "
            "number that has no address point"
        ),
    )
    intersections_item_id: str = Field(
        default="aa2c053c590046a7b4f17583110ea72a",
        description=(
            "Portal item ID of the street-intersection layer "
            "(Streets_Intersections_Hosted) used by find_intersection "
            "and by find_address's cross_streets"
        ),
    )
